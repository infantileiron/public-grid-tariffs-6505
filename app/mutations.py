from app.domain import contracts
from app.domain.contracts import COMMANDS
from app.domain.workflow import apply, has_quotes
from app.errors import BusinessError, Conflict
from app.inventory import change_number, ingest, rows_at_head, snapshot_digest
from app.jsoncodec import dump, integer, object_value, text
from app.policies import get, stage
from app.releases import active, checked_snapshot, publish, require_generation
from app.search import context_for, execute


def _context_generation(db, command, request, expected, actor):
    """Bind the tracking application to the live generation.

    A quote taken before an unrelated change (another supplier's zone, say) is
    still usable: the selected card is re-checked against current data and the
    live generation is recorded. A changed trial bill on the selected card is a
    hard conflict, so a stale quotation cannot register and leaves the shared
    slot empty. A quote-less application keeps the strict generation check.
    """
    if command == "follow_rate" and has_quotes(request):
        integer(expected, "expected_generation")
        current = active(db)
        if current is None:
            raise BusinessError("Publish a catalog before applying operations")
        if current["generation"] != expected and not _quotes_current(db, request, current, actor):
            raise Conflict("Quotation changed after it was issued",
                           details={"generation": current["generation"]})
        return current["generation"], current
    return expected, require_generation(db, expected)


def _quotes_current(db, request, current, actor):
    if not isinstance(request.get("eligibility"), dict):
        return True  # let the domain return its eligibility error instead of a conflict
    rows = [body for _, _, body in checked_snapshot(db, current)]
    try:
        result = execute(request["eligibility"], rows, get(db, current["revision"]),
                         context_for(actor, current, request))
    except BusinessError:
        return True  # malformed conditions are reported by the domain, not as stale quotes
    except (ValueError, TypeError, KeyError, OverflowError):
        return True
    item = next((row for row in result["items"] if row["id"] == request.get("rate")), None)
    if item is None:
        return False
    return all(item[field] == request[candidate] for candidate, field in
               (("regular_cents", "regular_cents"), ("常班试算", "regular_cents"),
                ("shift_cents", "shift_cents"), ("移班试算", "shift_cents")) if candidate in request)


def operate(db, actor, command, payload, expected):
    command = text(command, "command", 70)
    if command not in COMMANDS:
        raise BusinessError("Unknown business operation")
    viewer_commands = getattr(contracts, "VIEWER_COMMANDS", ())
    publisher_commands = getattr(contracts, "PUBLISHER_COMMANDS", set(COMMANDS) - set(viewer_commands))
    if command in publisher_commands:
        actor.require("publish")
    elif command not in viewer_commands:
        actor.require("edit")
    request = object_value(payload, "operation payload")
    expected, current = _context_generation(db, command, request, expected, actor)
    if current is None:
        raise BusinessError("Publish a catalog before applying operations")
    current_records = rows_at_head(db)
    if current["high_water"] != change_number(db) or current["checksum"] != snapshot_digest(current_records):
        raise Conflict("A draft differs from the live release. Publish it explicitly before operating.")
    revision = current["revision"]
    policy = get(db, revision)
    try:
        result = object_value(apply(command, request, [row[2] for row in current_records],
                                    policy, context_for(actor, current, request)), "operation result")
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        raise BusinessError(str(error)[:300]) from error
    changes = result.get("changes", [])
    if not isinstance(changes, list):
        raise BusinessError("Business operation must emit a list of changes")
    versions = {row[0]: row[1] for row in db.execute("SELECT id,sequence FROM documents")}
    events = []
    for row in changes:
        item = dict(object_value(row, "emitted record"))
        key = item.get("id")
        withdrawal = item.pop("withdrawn", False)
        sequence = versions.get(key, 0) + 1
        versions[key] = sequence
        events.append({"id": key, "sequence": sequence, "record": item, "withdrawn": withdrawal})
    if events:
        ingest(db, events)
    if "policy" in result:
        proposed = object_value(result["policy"], "emitted policy")
        revision = stage(db, proposed, actor.name)["revision"]
        if revision != current["revision"]:
            actor.require("publish")
    if events or revision != current["revision"]:
        # Validate supported query shapes before atomic mutation publication.
        from app.domain.contracts import DEMOS
        updated = [row[2] for row in rows_at_head(db)]
        policy = get(db, revision)
        for query, _ in DEMOS:
            execute(query, updated, policy, context_for(actor, current, query))
        current = publish(db, revision, expected, actor.name)
    response = object_value(result.get("response", {}), "operation response")
    dump(response)
    return {"response": response, "changed": [event["id"] for event in events],
            "generation": current["generation"], "revision": current["revision"]}
