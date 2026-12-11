from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
import unicodedata


KEY = re.compile(r'[^\W_][\w-]{0,49}\Z',re.ASCII)

# Exact money is carried in nano-yuan (1e-9 yuan). One cent is 1e7 nano-yuan,
# which is enough to represent prices such as 0.7000176 yuan/kWh without a
# binary floating point detour. Totals are rounded half-up once, at the end.
NANO_PER_YUAN = 1_000_000_000
NANO_PER_CENT = 10_000_000


def key(value,label):
    if not isinstance(value,str) or not KEY.fullmatch(value):
        raise ValueError(f'{label}编号无效')
    return value


def quantity(value,label,low=0,high=100_000):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'{label}须使用 {low} 至 {high} 的整数')
    return value


def local_day(value):
    if not isinstance(value,str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}',value,re.ASCII):
        raise ValueError('查询日期须为 YYYY-MM-DD')
    return date.fromisoformat(value)


def normalized(value):
    if not isinstance(value,str) or len(value)>80:
        raise ValueError('季节词应为最多 80 字的文本')
    return unicodedata.normalize('NFKC',value).strip().casefold()


def matches_season(month, intervals):
    return any(start <= month <= end if start <= end else month >= start or month <= end for start,end in intervals)


def _exact(value,label):
    if type(value) is Decimal:
        return value
    if type(value) is int:
        return Decimal(value)
    if type(value) is float:
        return Decimal(str(value))
    if isinstance(value,str) and value.strip():
        try:
            return Decimal(value.strip())
        except InvalidOperation as error:
            raise ValueError(f'{label}不是有效金额') from error
    raise ValueError(f'{label}不是有效金额')


def _tier_values(value,label):
    if isinstance(value,dict):
        names=(('peak','峰'),('flat','平'),('valley','谷'))
        result=[]
        for english,chinese in names:
            if english in value:
                result.append(value[english])
            elif chinese in value:
                result.append(value[chinese])
            elif chinese+'段' in value:
                result.append(value[chinese+'段'])
            else:
                raise ValueError(f'{label}缺少{chinese}段单价')
        return result
    if isinstance(value,(list,tuple)):
        if len(value)!=3:
            raise ValueError(f'{label}需提供峰平谷三档单价')
        return list(value)
    return [value,value,value]


# nano-yuan per unit for each supported price field.
PRICE_SCALES=(
    ('nano_yuan',1),('nano_yuan_per_kwh',1),
    ('yuan',NANO_PER_YUAN),('yuan_per_kwh',NANO_PER_YUAN),('unit_yuan',NANO_PER_YUAN),
    ('price_yuan',NANO_PER_YUAN),
    ('cents_per_kwh',NANO_PER_CENT),('price_cents',NANO_PER_CENT),
    ('milli_cents',10_000),('milli_yuan',1_000_000),
)


def prices(rate):
    for name,scale in PRICE_SCALES:
        if name in rate:
            values=_tier_values(rate[name],name)
            return [int((_exact(item,f'{name}单价')*scale).to_integral_value(rounding=ROUND_HALF_UP))
                    for item in values]
    raise ValueError('价卡缺少峰平谷单价')


def fixed_charge(rate):
    for name,scale in (('charge_nano',1),('charge',NANO_PER_CENT),('fixed_cents',NANO_PER_CENT),
                       ('fixed_fee_cents',NANO_PER_CENT),('fixed_yuan',NANO_PER_YUAN),
                       ('charge_yuan',NANO_PER_YUAN),('fixed_fee_yuan',NANO_PER_YUAN),
                       ('fixed',NANO_PER_YUAN)):
        if name in rate:
            return int((_exact(rate[name],'固定费')*scale).to_integral_value(rounding=ROUND_HALF_UP))
    return 0


def bill(rate, loads):
    unit=prices(rate)
    total=fixed_charge(rate)+sum(value*rate_unit for value,rate_unit in zip(loads,unit,strict=True))
    return (total + NANO_PER_CENT//2)//NANO_PER_CENT


def disqualified(rate, zone, meter, usage, day):
    if rate['zone'] != zone or meter not in rate['meter'] or usage not in rate['usage']:
        return '供电区、表型或用途不适用'
    closing = local_day(rate['withdraw_on']) if rate.get('withdraw_on') else local_day(rate['end'])
    if rate['status'] != 'open' or not local_day(rate['start']) <= day < min(local_day(rate['end']),closing):
        return '当前受理期已过或未到'
    if not matches_season(day.month, rate['months']):
        return '月份未落在计费季节'
    return None


SHIFT_FIELDS=('shift_kwh','shift','shifted_kwh','移班电量','移班')


def shifted_loads(value):
    """Read the optional 「移班电量」 next to the peak/flat/valley kWh.

    A shift moves energy from peak to flat, matching the cold-storage case:
    the regular shift runs on 3125 kWh at peak, a moved shift keeps 3123 on
    peak and puts 2 kWh on flat. A pair form ([moved_from_peak, moved_to_flat])
    is accepted, provided both sides are equal.
    """
    if value is None:
        return None
    if isinstance(value,dict):
        for name in SHIFT_FIELDS:
            if name in value:
                value=value[name]
                break
        else:
            raise ValueError('移班电量需提供移出与移入电量')
    if (isinstance(value,(list,tuple)) and len(value)==2
            and all(type(item) is int for item in value)):
        out,into=quantity(value[0],'移班电量',0,30000),quantity(value[1],'移班电量',0,30000)
        if out!=into:
            raise ValueError('移班电量需峰段移出与平段移入相等')
        return out
    return quantity(value,'移班电量',0,30000)


def apply_shift(loads,moved):
    if not moved:
        return tuple(loads)
    peak,flat,valley=loads
    if moved>peak:
        raise ValueError('移班电量不能超过峰段电量')
    return (peak-moved,flat+moved,valley)


def request_loads(value):
    if not isinstance(value,list) or len(value)!=3:
        raise ValueError('需提供峰平谷三档整数千瓦时')
    return tuple(quantity(item,'千瓦时',0,30000) for item in value)
