"""Resolve predecimal accounting expressions within the ledger's own currency rules."""
from fractions import Fraction
import re
import unicodedata

CONFIRMED = 'ledger_expression_confirmed'
TOKEN = re.compile(r'([0-9]{1,8}(?:/[0-9]{1,6})?)\s*([^\W\d_][\w.]{0,11})', re.UNICODE)


def mark(value):
    from .journal import text
    token = unicodedata.normalize('NFKC', text(value, 'mark', 12)).casefold().rstrip('.')
    if not token.isalpha():
        raise ValueError('denomination_mark_must_use_letters')
    return token


def year(value, label):
    from .journal import integer
    return integer(value, 900, 2100, label)


def fraction(value, label):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,8}(?:/[0-9]{1,6})?', value):
        raise ValueError(f'{label} must use an integer or rational notation')
    try:
        parsed = Fraction(value)
    except ZeroDivisionError as exc:
        raise ValueError('denominator_cannot_be_zero') from exc
    return parsed


def context(value, label):
    from .journal import text
    name = unicodedata.normalize('NFKC', text(value, label, 44)).casefold()
    return '-'.join(name.split())


def clean(data):
    from .journal import text
    rules = data.get('denominations')
    if not isinstance(rules, dict) or not 1 <= len(rules) <= 12:
        raise ValueError('denominations must contain 1–12 ratios')
    parsed = {}
    for label, amount in rules.items():
        key = mark(label)
        ratio = fraction(amount, 'ratio')
        if key in parsed or ratio <= 0:
            raise ValueError('duplicate_or_zero_denomination')
        parsed[key] = str(ratio)
    start = year(data.get('start_year'), 'start_year')
    end = year(data.get('end_year'), 'end_year')
    if start > end:
        raise ValueError('ledger_valid_years_reversed')
    return {'denominations': parsed, 'region': context(data.get('region'), 'region'),
            'ledger': context(data.get('ledger'), 'ledger'), 'base_unit': text(data.get('base_unit'), 'base_unit', 40),
            'start_year': start, 'end_year': end, 'authority': text(data.get('authority'), 'authority')}


def keys(item):
    return {f'{item["region"]}/{unit}' for unit in item['denominations']}


def parse(notation):
    from .journal import text
    value = unicodedata.normalize('NFKC', text(notation, 'notation', 200)).casefold()
    amount = []
    pointer = 0
    for token in TOKEN.finditer(value):
        gap = value[pointer:token.start()]
        if gap.strip() not in ('', '+') or (not amount and gap.strip()):
            raise ValueError('unrecognized_separator_or_component')
        amount.append((mark(token.group(2)), fraction(token.group(1), 'amount')))
        pointer = token.end()
    if not 1 <= len(amount) <= 12 or value[pointer:].strip():
        raise ValueError('incomplete_ledger_expression')
    return amount


def query(data):
    ledger = data.get('ledger')
    return {'items': parse(data.get('notation')), 'region': context(data.get('region'), 'region'),
            'year': year(data.get('year'), 'year'),
            'ledger': None if ledger is None else context(ledger, 'ledger')}


def terms(value):
    return [f'{value["region"]}/{unit}' for unit, _ in value['items']]


def arithmetic(rules, components):
    total = Fraction(0)
    missing = set()
    breakdown = []
    for code, qty in components:
        if code not in rules:
            missing.add(code)
            continue
        product = qty * Fraction(rules[code])
        breakdown.append({'mark': code, 'quantity': str(qty), 'value': str(product)})
        total += product
    return (None if missing else str(total)), breakdown, sorted(missing)


def evaluate(hits, value):
    interpretations, undetermined = [], []
    for hit, warnings in hits:
        row = hit.content
        if not row['start_year'] <= value['year'] <= row['end_year']:
            continue
        if value['ledger'] and value['ledger'] != row['ledger']:
            continue
        exact, expanded, missing = arithmetic(row['denominations'], value['items'])
        formatted = dict(hit.evidence(), total=exact, components=expanded, unknown_marks=missing, warnings=warnings)
        (undetermined if missing else interpretations).append(formatted)
    signatures = {(item['base_unit'], item['total']) for item in interpretations}
    if not interpretations:
        outcome = 'unknown_denominations' if undetermined else 'ledger_context_unpublished'
    elif len(signatures) > 1:
        outcome = 'conflicting_ledger_conventions'
    elif any(item['warnings'] for item in interpretations):
        outcome = 'archivist_review_required'
    else:
        outcome = CONFIRMED
    return {'outcome': outcome, 'matches': interpretations, 'match_ids': [item['id'] for item in interpretations],
            'partial': undetermined, 'normalized_region': value['region'], 'as_of_year': value['year']}


def reconcile_pages(db, data):
    from .decisions import live_search
    entries = data.get('postings')
    if not isinstance(entries, list) or not 2 <= len(entries) <= 30:
        raise ValueError('postings must contain 2–30 debit or credit entries')
    grouped = {}
    issues = []
    for position, line in enumerate(entries, 1):
        if not isinstance(line, dict) or line.get('side') not in ('debit', 'credit'):
            raise ValueError('every posting needs a debit or credit side')
        proposal = live_search(db, dict(data, notation=line.get('notation')))
        if proposal['outcome'] != CONFIRMED:
            issues.append({'line': position, 'outcome': proposal['outcome']})
            continue
        match = proposal['matches'][0]
        unit = match['base_unit']
        amounts = grouped.setdefault(unit, {'debit': Fraction(0), 'credit': Fraction(0)})
        amounts[line['side']] += Fraction(match['total'])
    totals = {unit: {'debit': str(value['debit']), 'credit': str(value['credit']),
                     'difference': str(value['debit'] - value['credit'])} for unit, value in grouped.items()}
    return {'totals': totals, 'issues': issues,
            'balance': 'indeterminate' if issues else ('balanced' if all(item['difference'] == '0' for item in totals.values()) else 'out_of_balance')}
