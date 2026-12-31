"""ST-003. Общий поиск и сборка черновиков. Никаких действий с заказами."""
from collections import defaultdict, Counter
from decimal import Decimal, ROUND_HALF_UP
from itertools import islice
from pathlib import Path
import argparse
import json
import math
import re
import sys

import order as core
from order import DraftError, norm, unit_code, money


def number(value):
    if value is None:
        return None
    return int(value) if value == int(value) else float(value)

# Артикулы сопоставляются целиком. Похожие обозначения не являются псевдонимами.
CODE = re.compile(r'(?<![\w-])(?:[a-zа-я0-9]+[-_/])+[а-яa-z0-9]+(?![\w-])', re.I)
LABEL = re.compile(r'^\s*\[(\d+)\]\s*')
DIM = re.compile(r'(?<=\d)\s+на\s+(?=\d{2,}\b)')
MORE_UNITS = {
    'кор': r'кор|короб(?:ка|ки|ок|ку|ов)?|коробк[аиу]',
    'пара': r'пар[аыу]?', 'л':r'л|литр(?:а|ов)?',
    'м3': r'м³|м3', 'кассета': r'кассет[аыу]?',
}
# Согласуем формы в прайсе, решении и письме через одну каноническую единицу.
# Не отбрасываем окончания у произвольных слов и не конвертируем тару в её содержимое.
for stem in ('баллон', 'поддон', 'ящик', 'пакет', 'рулон', 'лист', 'набор', 'блок'):
    MORE_UNITS[stem] = stem + r'(?:а|и|ы|ов|у|е|ом|ам|ами|ах)?'
MORE_UNITS['рулон'] += r'|рул'
MORE_UNITS.update({
    'мешок': r'меш(?:ок|к(?:а|и|ов|у|е|ом|ам|ами|ах))',
    'паллета': r'паллет(?:а|ы|у|е|ой|ам|ами|ах)?|палет(?:а|ы|у|е|ой|ам|ами|ах)?',
    'ведро': r'вед(?:ро|ра|ер|ру|ром|рам|рами|рах)',
    'тонна': r'т|тонн(?:а|ы|у|е|ой|ам|ами|ах)?',
    'кг': r'кг|килограмм(?:а|ов|ы|у|ом|ам|ами|ах)?',
})
core.UNITS.update(MORE_UNITS)
core.UNITS['компл'] += r'|комп|к-т[аы]?|компл-т'
core.UNITS['упак'] += r'|упаковках|упаковке|пачку'
core.UNITS['м'] += r'|погонн\w* метр\w*|п\.? ?м'
QUNIT = '|'.join('(?:'+x+')' for x in core.UNITS.values())
WORDS = dict(core.WORD_NUMBERS, одному=1, двух=2, тремя=3, двенадцать=12, двадцать=20)
NUM = r'(?<![\w×.,])(?:\d+(?:[.,]\d+)?|'+'|'.join(WORDS)+r')(?![\d×])'
NOUN = re.compile(r'(?P<n>'+NUM+r')\s*(?P<u>'+QUNIT+r')(?![\w²³/])')
INVERSE = re.compile(r'(?<!\w)(?P<u>'+QUNIT+r')\.?\s*[:—-]?\s+(?P<n>'+NUM+r')(?!\w)')
SPECS = re.compile(r'\b(?:типоразмер\w*|тип|размер|класс|№|толщин\w*|диаметр\w*|длин\w*|ширин\w*)\s*[:№-]?\s*\d+(?:[.,]\d+)?\b|'
                   r'\b\d+\s*(?:-?й\s*)?типоразмер\w*|\d+(?:[.,]\d+)?\s*(?:мм|мкм|микрон\w*|см|дюйм\w*|м³/ч|м3/ч|куб\w*|карман\w*|руб\w*|₽|%|")|'
                   r'\d+(?:×\d+)+|№\s*\d+|\b[а-яa-z]+\d+\b')
CORRECT = re.compile(r'хотя нет|\bнет,|поправ|исправ|точнее|передум|\bне\s+\d+.*?\bа\s+|\bвместо\b|итого|окончател|замени')
CATEGORIES = {'article','choice','qty','unit','price','repeat'}
DEFAULT = {'article':'Какой артикул нужен? Проверьте обозначение по прайсу.',
           'choice':'Какое исполнение выбрать из подходящих вариантов?',
           'qty':'Какое точное количество нужно?',
           'unit':'В каких единицах и сколько заказываете по прайсу?',
           'price':'Менеджеру — уточните цену этой позиции.',
           'repeat':'Позиция повторяется. Сколько нужно всего?'}


def key(s):
    return str(s or '').strip().casefold()


def plain(s):
    return DIM.sub('×', norm(s)).replace('м²','м2')


def features(text):
    s = plain(text)
    parts = re.findall(r'[а-яa-z]+\d+|\d+(?:[.,]\d+)?|[а-яa-z]+',s)
    result = {w[:5] if w.isalpha() else w.replace(',','.') for w in parts if len(w)>1 or w.isdigit()}
    result.update(re.findall(r'\d+(?:×\d+)+',s))
    result.update(v for _,v in core.tokens(s))
    return result


class Catalog:
    def __init__(self, items):
        self.items = items
        self.by_code = defaultdict(list)
        self.index = defaultdict(list)

        for i, item in enumerate(items):
            if item['article']:
                self.by_code[key(item['article'])].append(i)
            for f in features(item['full']):
                self.index[f].append(i)

        self.weights = {f: math.log((1+len(items))/len(rows))+.1 for f,rows in self.index.items()}

    def codes(self,text):
        words = re.findall(r'[\w./-]+',text)
        return {key(w.strip('.,-')) for w in words if key(w.strip('.,-')) in self.by_code}

    def lookup(self,text):
        exact = sorted(i for c in self.codes(text) for i in self.by_code[c])
        if exact:
            return exact, len(exact)
        scores = Counter()
        query=NOUN.sub(' ',plain(grouped_text(text, for_search=True)))
        for f in sorted(features(query)):
            for i in self.index.get(f,()):
                scores[i] += self.weights[f]
        ordered = scores.most_common()
        ties = sum(abs(s-ordered[0][1]) < .00001 for _,s in ordered)
        return [i for i,_ in ordered], ties

    def notice(self,text,item):
        if self.codes(text) == {key(item['article'])}:
            return ''
        missing = core.fits(plain(text),item['full'])
        if missing:
            return 'Сверить признаки '+', '.join(missing)
        ordered,ties = self.lookup(text)
        if not ordered or self.items[ordered[0]] != item or ties>1:
            return 'Проверить выбор среди близких позиций'
        return ''


def sources(path):
    files = sorted(path.glob('*.txt')) if path.is_dir() else [path]
    if not files:
        raise DraftError('Нет писем TXT')
    return {p.stem:{n:t.strip() for n,t in enumerate(p.read_text(encoding='utf-8-sig').splitlines(),1)
                    if t.strip()} for p in files}


def scan(catalog, letters, limit=3):
    for name,lines in letters.items():
        print('==',name)
        for n,text in lines.items():
            hits,ties = catalog.lookup(LABEL.sub('',text))
            print(f'{n} {text}')
            if hits:
                rows = [catalog.items[i] for i in hits[:limit]]
                print('  '+' / '.join(f"{r['article']} {r['full']} ({r['unit']}, {money(r['price']) or 'нет цены'})"
                                     for r in rows)+(f' [равных {ties}]' if ties>1 else ''))


def dec(token):
    return Decimal(str(WORDS.get(token,token)).replace(',','.'))


# Проверяем всю последовательность до norm(), иначе табуляция станет пробелом,
# а после удаления размеров/номеров последняя тройка станет отдельным числом.
SPACE = r'[ \u00a0\u202f\u2009]'
GROUPED = re.compile(r'[1-9]\d{0,2}(?:' + SPACE + r'\d{3})+(?:[.,]\d+)?')
ADJACENT = re.compile(r'(?<![\w.,/_-])\d+(?:[.,]\d+)?(?:\s+\d+(?:[.,]\d+)?)+')
NOT_AMOUNT = re.compile(r'(?:№|#|\b(?:номер|код|артикул|арт\.?|(?:типо)?размер\w*|габарит\w*|тип|модель|телефон|'
                        r'длина|ширина|толщина|диаметр|высота|инн|индекс|счет|заказ))\s*[:№#-]?\s*$')
UNIT_AFTER = re.compile(r'^\s*(?:'+QUNIT+r')(?![\w²³/])')
UNIT_BEFORE = re.compile(r'(?<!\w)(?:'+QUNIT+r')\.?\s*[:—-]?\s+$')
PACK_UNITS = {'мешок', 'кор', 'ящик', 'упак', 'поддон', 'паллета', 'ведро', 'баллон', 'пакет'}
COUNT_BEFORE = re.compile(r'\b(?:количество|кол-во|нужно|заказываем|итого)\s*[:—-]?\s*$')


def grouped_text(text, *, for_search=False):
    """Скрыть неоднозначные группы от проверки количества, не трогая цитату."""
    def replace(m):
        digits = m.group()
        # Признаки и размеры нужны поиску, но не участвуют в подсчёте.
        excluded = digits if for_search else ' [группа] '
        before, after = text[:m.start()].lower(), text[m.end():].lower()
        if not GROUPED.fullmatch(digits) or NOT_AMOUNT.search(before):
            return excluded
        if re.match(r'\s*(?:[xх×*]|на\b|мм\b|см\b)', after) or re.search(r'\d\s*[xх×*]\s*$',before):
            return excluded
        explicit = UNIT_BEFORE.search(before) or COUNT_BEFORE.search(before)
        if not explicit and not UNIT_AFTER.match(after):
            return excluded
        # Два трёхзначных размера с пробелом могут выглядеть как тысячи.
        if (re.fullmatch(r'\d{3}' + SPACE + r'\d{3}', digits) and not digits.endswith('000')
                and not (COUNT_BEFORE.search(before) and UNIT_AFTER.match(after))):
            return excluded
        return re.sub(SPACE, '', digits)
    return ADJACENT.sub(replace, text)


def expression(value):
    value = re.sub(r'\s*([+*×])\s*', r'\1', str(value).strip())
    return ADJACENT.sub(lambda m: re.sub(SPACE, '', m[0]) if GROUPED.fullmatch(m[0]) else '?',
                        value).replace(',','.').replace('×','*')


def quantity(text,expr,unit,item):
    """Проверить числовое основание независимо от объяснения модели."""
    if expr in (None,''):
        return None,'qty',''
    raw = LABEL.sub('', text)
    # Позиция прайса отделяет название от количества («ящики АБ-10 3 шт»).
    # Граница не даёт сопоставить название тары с числом за артикулом.
    raw = re.sub(r'(?<!\w)' + re.escape(item['article']) + r'(?!\w)', ' | ', raw, flags=re.I)
    s = plain(grouped_text(raw))
    s = re.sub(r'^\d{1,3}[.)]\s+', ' ', s)
    s = SPECS.sub(' ',CODE.sub(' ',s))
    s = re.sub(r'(?<=\d)\s+укладк\w*\b', ' нераспознано',s)
    matches = list(re.finditer(NUM+r'(?![а-яa-z])',s))
    found = [dec(m.group()) for m in matches]
    direct = list(NOUN.finditer(s))
    near = [(m.start('n'), dec(m['n']),unit_code(m['u'])) for m in direct]
    near += [(m.start('n'),dec(m['n']),unit_code(m['u'])) for m in INVERSE.finditer(s)
             if not any(m.start('u')==a.start('u') or m.start('n')==a.start('n') for a in direct)]
    near.sort()
    found += [v for pos,v,_ in near if not any(m.start()==pos for m in matches)]
    expr = expression(expr)
    if not re.fullmatch(r'\d{1,8}(?:\.\d{1,4})?(?:[+*]\d{1,8}(?:\.\d{1,4})?){0,5}',expr):
        return None,'qty',''
    operands = [Decimal(n) for n in re.split('[+*]',expr)]
    if Counter(operands)-Counter(found) or min(operands)<=0:
        return None,'qty',''
    count = sum(math.prod(Decimal(n) for n in part.split('*')) for part in expr.split('+'))
    if len(operands)>1:
        if ('*' in expr and not re.search(r'\bпо\b|кажд',s)) or ('+' in expr and not re.search(r'плюс|добав|еще|\+',s)):
            return None,'qty',''
    sold = unit_code(item['unit'])
    if count != count.to_integral() and sold in PACK_UNITS | {'шт', 'лист'}:
        return None,'qty',''
    # Фасовка не даёт оснований брать массу одного места за весь заказ.
    if sold in {'кг', 'л', 'тонна'} and any(u in PACK_UNITS for _, _, u in near):
        return count,'unit',''
    if not sold or (unit and unit_code(unit)!=sold):
        return count,'unit',''
    if len(operands)>1 and CORRECT.search(s):
        return None,'qty',''
    if CORRECT.search(s) and len(set(found))>1:
        expected = found[0] if re.search(r'\d+\s*(?:шт\.?\s*)?вместо\s+\d+',s) else found[-1]
        if count!=expected:
            return None,'qty',''
    elif len({q for _,q,u in near if u==sold})>1 and len(operands)==1:
        return None,'qty',''
    active = [(q,u) for _,q,u in near if q in operands]
    if active and any(u!=sold for q,u in active):
        return count,'unit',''
    if (len(set(found))>1 or '[группа]' in s) and re.search(r'\b(?:или|либо)\b',s):
        return None,'qty',''
    if not active:
        if near and CORRECT.search(s) and len(operands)==1:
            if near[-1][2]!=sold:
                return count,'unit',''
            return count,'',''
        if near and len(operands)==1:
            return None,'qty',''
        if core.pack_word(s) or 'нераспознано' in s:
            return count,'unit',''
        if not unit and sold!='шт':
            return count,'unit',''
        if re.search(r'\b(?:укладк|связк|поддон|короб|ящик|лотк|кип|мешк|палет|блок|комплект)\w*',s):
            return count,'unit',''
        if any(re.match(r'\s+[а-я]{2,}',s[m.end():]) and dec(m.group()) in operands for m in matches):
            return count,'','Сверить единицу после количества'
    if len(set(found)-set(operands)) and not CORRECT.search(s):
        if not near and len(set(found))>1:
            return count,'qty',''
        return count,'','В цитате есть другие числа'
    return count,'',''


def clean(value):
    if value is None:
        return ''
    if not isinstance(value,str) or re.search(r'[\r\n]|\d\s*(?:руб|₽)',value,re.I):
        raise DraftError('Пояснения и вопросы — одна строка без денежных сумм')
    return value.strip()


def replacement(catalog, text):
    """Вернуть только однозначно действующую часть пары известных кодов."""
    matches = list(CODE.finditer(text))
    if len(matches)!=2 or len(catalog.codes(text))!=2:
        return text, ''
    a, b = matches
    pre = plain(text[:a.start()])
    mid = plain(text[a.end():b.start()]).strip(' ,—-')
    if re.search(r'\b(?:или|либо|не менять|не заменять|не заменяйте)\b', plain(text)):
        return text, ''
    if (re.search(r'(?:^|\s)вместо$',pre) and mid in ('', 'нужен', 'нужно', 'возьмем', 'дайте', 'берем', 'ставьте')
            or mid in ('заменить на','замените на','меняем на','заменяем на','замена на','заменили на')
            or re.search(r'\b(?:замена|замените|заменить|меняем|заменяем|заменили)$',pre) and mid=='на'
            or re.search(r'\bне$',pre) and mid=='а'):
        return text[:a.start()] + text[b.start():], a[0]
    if mid=='вместо':
        return text[:a.end()] + ' ' + text[b.end():], b[0]
    return text, ''


def separate(text):
    text = plain(text)
    return (not re.search(r'\b(?:не|или|либо|вместо|итого|всего)\b|\?', text)
            and bool(re.search(r'\b(?:отдельно|отдельн\w* (?:заказ\w*|строк\w*|парти\w*)|'
                               r'дополнительно|сверх|для другого (?:ящика|объекта|склада))\b', text)))


def line_result(catalog,src,raw):
    if not isinstance(raw,list) or not 4<=len(raw)<=8:
        raise DraftError('Нужны от 4 до 8 полей решения')
    n,article,expr,unit,reason,question,why,fragment = raw + [None]*(8-len(raw))
    if type(n)!=int or n not in src:
        raise DraftError(f'Нет строки письма {n}')
    whole = src[n]
    asked = (fragment or whole).strip()
    if not asked or asked not in whole:
        raise DraftError(f'Нет цитаты в строке {n}')
    question,why = clean(question),clean(why)
    if reason and reason not in CATEGORIES:
        raise DraftError('Неизвестный тип вопроса')
    if question and not reason:
        raise DraftError('Укажите тип вопроса')
    match = LABEL.match(whole)
    result = dict(id=match[1] if match else str(n),source=n,asked=asked,article=None,
                  name=None,qty=None,unit=None,price=None,sum=None,price_ref=None,
                  reason=None,question=None,notice=None,decision=None)
    ids = catalog.by_code.get(key(article),[])
    error = 'article' if not ids else 'choice' if len(ids)>1 else ''
    warnings = []
    if not error:
        item = catalog.items[ids[0]]
        result.update(article=item['article'],name=item['full'],unit=item['unit'],
                      price=number(item['price']),price_ref=item['ref'])
        text = LABEL.sub('',asked)
        text, removed = replacement(catalog, text)
        if removed and key(article) in catalog.codes(text):
            why = 'Явная замена ' + removed + ' на ' + item['article']
            if reason=='article':
                reason = question = ''
        stated = catalog.codes(text)
        foreign = [m[0] for m in CODE.finditer(text) if re.search(r'[а-яa-z]',m[0],re.I) and
                   re.search(r'\d',m[0]) and key(m[0])!=key(item['article']) and
                   not re.fullmatch(r'\d+-й',m[0])]
        if (stated and stated!={key(item['article'])}) or foreign:
            error='article'
        if fragment and replacement(catalog, LABEL.sub('',whole))[1] and asked!=whole:
            error='article'
        if fragment and CORRECT.search(plain(whole)) and not CORRECT.search(plain(fragment)):
            error='qty'
        qty,issue,note = quantity(text,expr,unit,item)
        result['qty'] = number(qty) if qty is not None else None
        error = error or issue or ('price' if not item['price'] else '')
        warnings = [s for s in (catalog.notice(text,item),note) if s]
        if reason=='price' and not error and not warnings and item['price'] and (stated=={key(article)} or not catalog.notice(text,item)):
            reason = question = ''
            why = (why + '. ' if removed else '') + 'Цена есть в прайсе, строка ' + str(item['ref'])
        if warnings:
            result['notice'] = '. '.join(warnings)
        if warnings and not (reason or error or len(why)>=5):
            error = 'choice' if warnings[0]!=note else 'qty'
        if not (error or reason):
            result['sum'] = number((Decimal(str(item['price']))*qty).quantize(Decimal('.01'),rounding=ROUND_HALF_UP))
    cause = reason or error
    if cause:
        result.update(reason=cause,question=question or DEFAULT[cause],
                      decision='Уточнить — '+(why or question or DEFAULT[cause]))
    elif why:
        result['decision'] = ('Замечание снято — ' if warnings else 'Выбор — ')+why
    return result


FILE = re.compile(r'\b(?:файл\w*|вложени\w*|приложени[еияю]|прикреп\w*|прилага\w*|приложил\w*|прикладыва\w*|приложен[оаы]?)\b')
ADMIN = re.compile(r'\b(?:реквизит\w*|подпис\w*|договор\w*|доверенност\w*|сертификат\w*|'
                   r'паспорт\w*|устав\w*|оплат\w*|карт(?:а|очк\w*) (?:компании|предприятия))\b')
ORDER_PART = re.compile(r'\b(?:остальн\w*|остаток|товар\w*|позици\w*|количеств\w*|перечень|список|'
                        r'заказ\w*|заявк\w*|спецификаци\w*|номенклатур\w*|добавк\w*)\b')
AMEND = re.compile(r'^(?:p\.?\s*s\.?\s*[:.—-]?\s*)?(?:хотя\s+нет|нет(?=[,!])|поправ\w*|исправ\w*|'
                   r'точнее|вернее|передум\w*|на самом деле|лучше|все-таки|замени\w*|'
                   r'вместо|количество меня\w*|нужно не|не\s+\d+.*?\bа\b|окончательно|'
                   r'итого нужно|должно быть|ошиб\w*)\b')
NOT_QTY = re.compile(r'\b(?:телефон\w*|моб\w*|тел|инн|почт\w*|адрес\w*|отгруз\w*|достав\w*|'
                     r'дат[ауые]|срок\w*|реквизит\w*|подпис\w*)\b')


def missing_file(text):
    for part in re.split(r'[;\n!?]|\.\s+', norm(text)):
        if not FILE.search(part):
            continue
        if re.search(r'\bбез (?:файл|вложен)\w*\b', part):
            continue
        if re.search(r'\b(?:пришлите|вышлите|отправьте|сохраните)\b', part) and not ORDER_PART.search(part):
            continue
        if not ADMIN.search(part) or ORDER_PART.search(part):
            return True
    return False


def pending_changes(src, used, rows, general):
    """Проверяем всё письмо, даже если цитата позиции поглотила ссылку на файл."""
    incomplete = False
    missing = [str(n) for n, text in src.items() if missing_file(text)]
    if missing:
        incomplete = True
        general.append('Менеджеру — в письме есть ссылка на файл (стр. ' + ', '.join(missing)
                       + '). Где недостающие позиции? Проверьте вложение и полноту заказа.')
    previous = None
    for n in sorted(src):
        text = LABEL.sub('', norm(used[n])).lstrip(' ,:;—-')
        if (AMEND.search(text) and re.search(r'\d', text)
                and not NOT_QTY.search(text) and not re.search(r'\b\d{1,2}[./]\d{1,2}[./]\d{2,4}\b', text)):
            incomplete = True
            target = n if any(r['source'] == n for r in rows) else previous
            affected = [r for r in rows if r['source'] == target]
            question = f'Менеджеру — в строке {n} есть поправка. Какое количество верно?'
            if affected:
                for row in affected:
                    row.update(sum=None, qty=None, reason='qty',
                               question=' '.join(filter(None, [row['question'], question])),
                               decision='Уточнить — поправка в строке ' + str(n))
            else:
                general.append(question)
        if src[n].strip():
            previous = n
    return incomplete


def build(catalog,letters,draft):
    if not isinstance(draft,dict) or set(draft)-set(letters):
        raise DraftError('Проверьте имена писем')
    orders,questions = {},[]
    for name,src in letters.items():
        choices = draft.get(name,{})
        if not isinstance(choices,dict) or set(choices)-{'lines','questions','ignored'}:
            raise DraftError(f'{name} — лишние поля. Цена и сумма из прайса')
        rows,used,groups = [],dict(src),defaultdict(list)
        for raw in choices.get('lines',[]):
            row = line_result(catalog,src,raw)
            n = row['source']
            if row['asked'] not in used[n]:
                raise DraftError(f'{name}, строка {n} — повторное использование цитаты')
            used[n] = used[n].replace(row['asked'],' ',1)
            rows.append(row)
            if row['article']:
                groups[row['article']].append(row)
        for same in groups.values():
            if len(same)>1:
                if all(separate(row['asked']) for row in same[1:]) and all(
                        r['reason'] in (None,'repeat') for r in same):
                    # Снять лишь вопрос о повторе. Повторно проверить все прочие ограничения.
                    for row in same:
                        if row['reason']=='repeat':
                            raw = next(r for r in choices['lines'] if r[0]==row['source']
                                       and (r[7] if len(r)>7 and r[7] else src[r[0]])==row['asked'])
                            row.update(line_result(catalog,src,raw[:4]+[None,None]+raw[6:]))
                        if not row['question']:
                            row['decision'] = (row['decision'] or '') + ' Отдельная позиция по письму'
                    continue
                for row in same:
                    row['sum']=None
                    if not row['question']:
                        row.update(reason='repeat',question=DEFAULT['repeat'],decision='Уточнить — повтор в одном письме')
        unmatched = [{'source':n,'text':t.strip()} for n,t in used.items() if re.search(r'\w',t)]
        general = [clean(q) for q in choices.get('questions',[]) if q]
        incomplete = pending_changes(src, used, rows, general)
        ignored = [clean(q) for q in choices.get('ignored',[]) if q]
        questions.extend([name,r['id'],r['asked'],r['question']] for r in rows if r['question'])
        questions.extend([name,'','',q] for q in general)
        total = sum((Decimal(str(r['sum'])) for r in rows if r['sum'] is not None),Decimal(0))
        orders[name]=dict(lines=rows,total=number(total),unmatched=unmatched,ignored=ignored,questions=general)
        if incomplete:
            orders[name]['incomplete'] = True
    return dict(orders=orders,questions=questions)


FIELDS = ['id','source','asked','article','name','qty','unit','price','sum','price_ref','question','notice','decision']
HEAD = ['Письмо','№','Строка письма','Что просили','Артикул','По прайсу','Количество','Ед.',
        'Цена, руб.','Сумма, руб.','Строка прайса','Вопрос','Замечание','Решение и причина']


def tables(result):
    lines,other,totals = [HEAD],[['Письмо','Строка','Статус','Фрагмент']], [['Письмо','Строк','Без суммы','Посчитано, руб.']]
    partial = any(o.get('incomplete') or o['unmatched'] for o in result['orders'].values())
    if partial:
        totals[0].append('Полнота')
    for name,order in result['orders'].items():
        rows=order['lines']
        lines.extend([name]+[r[f] for f in FIELDS] for r in rows)
        totals.append([name,len(rows),sum(r['sum'] is None for r in rows),order['total']])
        if partial:
            status = 'Предварительный итог' if order['unmatched'] else ''
            totals[-1].append('Неполный итог' if order.get('incomplete') else status)
        other.extend([name,u['source'],'Не привязано',u['text']] for u in order['unmatched'])
        other.extend([name,None,'Не выполнено',t] for t in order['ignored'])
    return {'Итоги':totals,'Черновики':lines,'Вопросы':[['Письмо','№','Позиция','Вопрос']]+result['questions'],
            'Проверить':other}


def summary(result):
    orders = result['orders']
    tabs = tables(result)
    partial = sum(bool(o.get('incomplete')) for o in orders.values())
    note = f'Неполный итог у писем — {partial}. ' if partial else ''
    count = sum(len(order['unmatched']) for order in orders.values())
    first = (note + f"Писем {len(orders)}, позиций {len(tabs['Черновики'])-1}, "
             f"без суммы {sum(t[2] for t in tabs['Итоги'][1:])}, вопросов {len(result['questions'])}. "
             f"Не привязано фрагментов {count}. "
             "Черновики и вопросы — draft.xlsx, draft.txt и result.json.")
    if not count:
        return first
    heading = 'Предварительный итог'
    if len(orders) == 1:
        heading += ' — ' + money(next(iter(orders.values()))['total']) + ' руб.'
    else:
        heading += ' для писем с неучтёнными фрагментами.'
    lines = [heading, first, 'Не учтено в расчёте, проверьте']
    fragments = ((name, part) for name, order in orders.items() for part in order['unmatched'])
    for name, part in islice(fragments, 5):
        prefix = name + ' · ' if len(orders) > 1 else ''
        text = part['text']
        if len(text) > 160:
            text = text[:159] + '…'
        lines.append(f"{prefix}Строка {part['source']} — {text}")
    if count > 5:
        lines.append(f'Осталось фрагментов — {count-5}. Полный список на листе «Проверить».')
    return '\n'.join(lines)


def export(result,out):
    import openpyxl as xl
    from openpyxl.styles import Alignment,Font,PatternFill
    from openpyxl.utils import get_column_letter
    out.mkdir(parents=True,exist_ok=True)
    book=xl.Workbook()
    book.remove(book.active)
    text = [summary(result)]
    for name,table in tables(result).items():
        sheet=book.create_sheet(name)
        sheet.freeze_panes='B2'
        text+=['',name]
        for n,values in enumerate(table,1):
            text.append(' | '.join('' if v is None else str(v).replace('|','\\|').replace('\t',' ') for v in values))
            for j,value in enumerate(values,1):
                c=sheet.cell(n,j,value)
                if isinstance(value,str):
                    if len(value)>32767:
                        raise DraftError('Слишком длинная строка для XLSX')
                    c.data_type='s'
                c.alignment=Alignment(wrap_text=True,vertical='top')
                if n==1:
                    c.font=Font(bold=True,color='FFFFFF')
                    c.fill=PatternFill('solid',fgColor='18485B')
                elif table[0][j-1].endswith('руб.'):
                    c.number_format='#,##0.00'
                elif name=='Черновики' and j==12 and value:
                    c.fill=PatternFill('solid',fgColor='FFF1CF')
            sheet.row_dimensions[n].height=32 if n==1 else 68
        for i,col in enumerate(zip(*table),1):
            sheet.column_dimensions[get_column_letter(i)].width=min(60,max(13,max(len(str(x)) for x in col)+3))
        sheet.auto_filter.ref=sheet.dimensions
    import tempfile
    previous=tempfile.tempdir
    try:
        tempfile.tempdir=str(out.resolve())
        book.save(out/'draft.xlsx')
    finally:
        tempfile.tempdir=previous
    (out/'draft.txt').write_text('\n'.join(text)+'\n',encoding='utf-8')
    (out/'result.json').write_text(json.dumps(result,ensure_ascii=False,indent=1,allow_nan=False)+'\n',encoding='utf-8')
    (out/'answer.txt').write_text(summary(result)+'\n',encoding='utf-8')


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['scan','build'])
    parser.add_argument('price',type=Path)
    parser.add_argument('letters',type=Path)
    parser.add_argument('choices',nargs='?',type=Path)
    parser.add_argument('--out',type=Path,default=Path('.'))
    parser.add_argument('--limit',type=int,default=3)
    args=parser.parse_args()
    catalog=Catalog(core.load_price(args.price))
    letters=sources(args.letters)
    if args.action=='scan':
        scan(catalog,letters,args.limit)
        return
    if not args.choices:
        parser.error('Нет файла решений')
    result=build(catalog,letters,json.loads(args.choices.read_text(encoding='utf-8-sig')))
    export(result,args.out)
    print(summary(result))


if __name__=='__main__':
    try:
        main()
    except (DraftError,ValueError,OSError,TypeError,ImportError) as err:
        sys.exit(f'Черновик не готов. {err}')
