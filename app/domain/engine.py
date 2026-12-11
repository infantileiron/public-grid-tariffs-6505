from collections import Counter

from .eligibility import (apply_shift, bill, disqualified, key, local_day, normalized,
                          request_loads, shifted_loads)


def quotes(rate, loads, moved):
    """Return the regular and shifted bill in cents for one tariff.

    Both numbers are produced by the same exact-arithmetic settlement path, so a
    trial quote and the settlement document can never disagree.
    """
    regular = bill(rate, loads)
    shift = bill(rate, apply_shift(loads, moved)) if moved is not None else None
    return regular, shift


def evaluate(query,records,policy,context):
    day=local_day(query.get('day'))
    zone=key(query.get('zone'),'供电区')
    meter=key(query.get('meter'),'计费表')
    usage=key(query.get('usage'),'用电用途')
    loads=request_loads(query.get('kwh'))
    moved=shifted_loads(query.get('shift_kwh',query.get('移班电量')))
    term=normalized(query.get('text',''))
    season=policy['aliases'].get(term)
    subscriptions={(row['rate'],row['revision']) for row in records if row.get('kind')=='subscription' and
                   row['status']=='watching' and row['owner']==context['actor']}
    items,reasons=[],Counter()
    for row in records:
        if row.get('kind')!='rate':
            continue
        if term and ((season and row['season']!=season) or (not season and term not in normalized(row['title']))):
            continue
        why=disqualified(row,zone,meter,usage,day)
        if why:
            reasons[why]+=1
            continue
        watched=(row['id'],row['revision']) in subscriptions
        regular,shift=quotes(row,loads,moved)
        # One shared tracking slot: recommend the lowest worst-case bill across
        # a regular and a moved shift. `worst_cents` is the price used for that
        # comparison; a saved preference only breaks ties within equal cost.
        worst=max(value for value in (regular,shift) if value is not None)
        items.append({'id':row['id'],'title':row['title'],'watching':watched,
                      'preview_cents':regular,'regular_cents':regular,'shift_cents':shift,
                      'worst_cents':worst,'season':row['season'],'notice':row['notice'],
                      'revision':row['revision'],'withdraw_on':row.get('withdraw_on')})
    items.sort(key=lambda row:(row['worst_cents'],row['regular_cents'],
                               row['shift_cents'] if row['shift_cents'] is not None else -1,
                               0 if row['watching'] else 1,row['id']))
    return {'items':items,'excluded':dict(reasons),'day':day.isoformat(),'season':season,'zones':[zone],
            'recommended':items[0]['id'] if items else None,
            'shift_kwh':moved if moved is not None else 0}
