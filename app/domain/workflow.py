from .eligibility import key, local_day, normalized, quantity
from .engine import evaluate


REGULAR_QUOTE=('regular_cents','regular_quote','regular','常班试算','常班报价')
SHIFT_QUOTE=('shift_cents','shift_quote','shift','移班试算','移班报价')


def _quote(payload,names,label):
    for name in names:
        if name in payload:
            value=payload[name]
            if value is None:
                return None
            return quantity(value,label,0,2**31-1)
    return None


def has_quotes(payload):
    return (any(name in payload for name in REGULAR_QUOTE)
            and any(name in payload for name in SHIFT_QUOTE))


def withdraw(payload,records):
    name=key(payload.get('rate'),'价卡')
    row=next((row for row in records if row.get('kind')=='rate' and row['id']==name),None)
    number=quantity(payload.get('revision'),'价卡修订',1,10_000_000)
    if row is None or row['revision']!=number or row.get('withdraw_on'):
        raise ValueError('价卡已经停投或版次已更新')
    day=local_day(payload.get('day'))
    if not local_day(row['start'])<=day<local_day(row['end']):
        raise ValueError('停投日需要位于原受理期内')
    notice=normalized(payload.get('notice'))
    if not notice or any(normalized(row.get('notice',''))==notice for row in records):
        raise ValueError('新通告缺失或已登记')
    result=dict(row,withdraw_on=day.isoformat(),notice=payload['notice'],revision=number+1)
    return {'changes':[result],'response':{'rate':name,'withdraw_on':result['withdraw_on'],'revision':result['revision']}}


def _existing(records,context,name,revision,watch):
    if any(row['id']==watch and not (row.get('kind')=='subscription' and row.get('owner')==context['actor']
                                     and row.get('rate')==name and row.get('revision')==revision)
           for row in records):
        raise ValueError('跟踪号冲突')
    return next((row for row in records if row.get('kind')=='subscription'
                 and row.get('owner')==context['actor'] and row.get('rate')==name
                 and row.get('revision')==revision),None)


def follow(payload,records,policy,context):
    watch=key(payload.get('watch'),'跟踪号')
    name=key(payload.get('rate'),'价卡')
    revision=quantity(payload.get('revision'),'跟踪版号',1,10_000_000)
    regular=_quote(payload,REGULAR_QUOTE,'常班试算')
    shift=_quote(payload,SHIFT_QUOTE,'移班试算')
    existing=_existing(records,context,name,revision,watch)
    if existing is not None:
        # A lost receipt must not consume the shared slot twice. The original
        # application replays to the same successful registration.
        if (regular is not None and existing.get('regular_cents') not in (None,regular)) or \
           (shift is not None and existing.get('shift_cents') not in (None,shift)):
            raise ValueError('所选卡的试算与已登记跟踪不符')
        return {'changes':[],'response':{'watch':existing['id'],'rate':name,'revision':revision,
                                         'regular_cents':existing.get('regular_cents'),
                                         'shift_cents':existing.get('shift_cents'),'duplicate':True}}
    request=payload.get('eligibility')
    if not isinstance(request,dict):
        raise ValueError('跟踪前需提供当期表型与用电条件')
    items=evaluate(request,records,policy,context)['items']
    item=next((row for row in items if row['id']==name and row['revision']==revision),None)
    if item is None:
        raise ValueError('条件不适用或价卡已经改版')
    if regular is not None and regular!=item['regular_cents']:
        raise ValueError('常班试算与当期结算不符')
    if shift is not None and shift!=item['shift_cents']:
        raise ValueError('移班试算与当期结算不符')
    if regular is None or shift is None:
        # A tracking request for a moved shift must quote both trials. For a
        # query without a shift the two settlements coincide; fill them in.
        if any(name in request for name in ('shift_kwh','shift','shifted_kwh','移班电量','移班')):
            raise ValueError('登记跟踪需随申请带上常班试算与移班试算')
        regular=item['regular_cents'] if regular is None else regular
        shift=item['shift_cents'] if shift is None else shift
    record={'id':watch,'kind':'subscription','owner':context['actor'],'rate':name,'revision':revision,
            'status':'watching','regular_cents':regular,'shift_cents':shift}
    if context.get('generation') is not None:
        record['quote_generation']=context['generation']
    return {'changes':[record],'response':{'watch':watch,'rate':name,'revision':revision,
                                           'regular_cents':regular,'shift_cents':shift}}


def apply(command,payload,records,policy,context):
    if command=='withdraw_rate':
        return withdraw(payload,records)
    if command=='follow_rate':
        return follow(payload,records,policy,context)
    raise ValueError('未知电价操作')
