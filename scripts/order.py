#!/usr/bin/env python3
"""Сверка черновика заказа с прайсом: цены берутся только из прайса, суммы считает скрипт.

    order.py price PRICE.csv|xlsx
    order.py find PRICE.csv|xlsx "кусок письма" ["ещё кусок" ...]
    order.py build PRICE.csv|xlsx LETTER.txt DRAFT.json [--out DIR]

Только стандартная библиотека. Ничего не отправляет и не записывает, кроме файлов в --out.
"""
import csv
import io
import json
import re
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


class DraftError(Exception):
    pass


# ---------- прайс ----------

def _xlsx_sheets(path):
    """Все листы по порядку книги: (имя, [(номер строки, ячейки)])."""
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    ns = {"m": main}
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        shared = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns):
                shared.append("".join(t.text or "" for t in si.iter("{%s}t" % main)))
        sheets = []
        if "xl/workbook.xml" in names and "xl/_rels/workbook.xml.rels" in names:
            targets = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))}
            for sh in ET.fromstring(z.read("xl/workbook.xml")).findall("m:sheets/m:sheet", ns):
                target = targets.get(sh.get("{%s}id" % rel), "").lstrip("/")
                target = target if target.startswith("xl/") else "xl/" + target
                if target in names:
                    sheets.append((sh.get("name"), target))
        if not sheets:
            sheets = [("Лист %d" % n, f) for n, f in enumerate(sorted(
                f for f in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", f)), start=1)]
        if not sheets:
            raise DraftError("в XLSX нет листов")
        for title, target in sheets:
            rows, last, seen = [], 0, set()
            for row in ET.fromstring(z.read(target)).findall(".//m:sheetData/m:row", ns):
                cells, col, refs = {}, 0, set()
                for c in row.findall("m:c", ns):
                    ref = re.match(r"[A-Z]+", c.get("r", ""))
                    if ref:
                        if c.get("r")[ref.end():].isdigit():
                            refs.add(int(c.get("r")[ref.end():]))
                        col = 0
                        for ch in ref.group():
                            col = col * 26 + ord(ch) - 64
                    else:
                        col += 1
                    kind = c.get("t")
                    if kind == "inlineStr":
                        value = "".join(t.text or "" for t in c.iter("{%s}t" % main))
                    else:
                        v = c.find("m:v", ns)
                        value = "" if v is None else v.text or ""
                        if kind == "s" and value:
                            value = shared[int(value)]
                    if col in cells or not 1 <= col <= 16384:
                        raise DraftError("неверная нумерация ячеек XLSX")
                    cells[col] = value if kind not in ("b","e","d") and c.find("m:f", ns) is None else ""
                number = int(row.get("r") or next(iter(refs), last + 1))
                if number < 1 or refs - {number}:
                    raise DraftError("неверная нумерация строк XLSX")
                if number in seen:
                    raise DraftError("в листе «%s» две строки с номером %d" % (title, number))
                seen.add(number)
                last = number
                width = max(cells) if cells else 0
                rows.append((number, [cells.get(i, "") for i in range(1, width + 1)]))
            yield title, rows


def header(row):
    found = {}
    for i, cell in enumerate(str(c).strip().lower() for c in row):
        for key, marks in (("article", ("артикул", "код")), ("name", ("наимен", "назван", "товар", "номенклат")),
                           ("unit", ("ед",)), ("price", ("цена",))):
            if key not in found and any(cell.startswith(m) for m in marks):
                found[key] = i
    return found if {"name", "price"} <= set(found) else None


def _csv_rows(path):
    """Разделитель берётся тот, при котором находится строка заголовков."""
    text = Path(path).read_text(encoding="utf-8-sig")
    for delimiter in (";", "\t", ","):
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        rows, start = [], 1
        for row in reader:
            rows.append((start, row))
            start = reader.line_num + 1
        if any(header(row) for _, row in rows):
            break
    return rows


def parse_price(value):
    if re.search(r"[\r\n]", str(value or "").strip()):
        return None
    s = re.sub(r" *(руб\.?|₽)$", "", str(value or "").strip(), flags=re.I)
    s = s.replace("\xa0", " ").replace("\u202f", " ").replace(",", ".")
    if re.fullmatch(r"(?:[0-9]{1,12}|[0-9]{1,3}(?: [0-9]{3}){1,3})(?:\.[0-9]{1,2})?", s):
        return float(s.replace(" ", ""))
    return None


def load_price(path):
    xlsx = str(path).lower().endswith(".xlsx")
    sheets = list(_xlsx_sheets(path)) if xlsx else [("", _csv_rows(path))]
    items, found_header = [], False
    for index, (title, rows) in enumerate(sheets):
        columns, section = None, ""
        for number, row in rows:
            head = header(row)
            if head:
                columns, found_header = head, True
                continue
            if columns is None:
                continue

            def cell(key):
                i = columns.get(key)
                return str(row[i]).strip() if i is not None and i < len(row) else ""

            filled = [str(c).strip() for c in row if str(c).strip()]
            if len(filled) == 1 and not cell("price"):
                section = filled[0]
                continue
            if cell("name"):
                items.append({"row": index * 1000000 + number,
                              "ref": "%s, стр. %d" % (title, number) if len(sheets) > 1 else str(number),
                              "section": section, "article": cell("article"), "name": cell("name"),
                              "full": ("%s %s" % (section, cell("name"))).strip(),
                              "unit": cell("unit"), "price": parse_price(cell("price"))})
    if not found_header:
        raise DraftError("в прайсе не найдены столбцы «Наименование» и «Цена»")
    return items


# ---------- разбор текста ----------

def norm(text):
    s = str(text).lower().replace("ё", "е").replace("″", '"').replace("”", '"').replace("“", '"')
    s = re.sub(r"(?<=\d)\s*[хx*]\s*(?=\d)", "×", s)
    return re.sub(r"\s+", " ", s).strip()


UNITS = {
    "шт": r"шт|штук|штуки|штука|штуку|штк",
    "упак": r"упак|уп|упк|упаковка|упаковки|упаковок|упаковку|пачка|пачки|пачек",
    "рулон": r"рулон|рулона|рулонов|рулоны|рул",
    "м2": r"м2|м²|кв\. ?м",
    "м": r"м|метр|метра|метров|пог\. ?м",
    "бухта": r"бухта|бухты|бухт|бухту",
    "компл": r"компл|комплект|комплекта|комплектов|комплекты|к-т",
    "кг": r"кг",
}


def unit_code(value):
    s = norm(value or "").split("(")[0].strip(" .")
    if not s:
        return None
    for code, pattern in UNITS.items():
        if re.fullmatch(pattern, s):
            return code
    return s


def units_in(quote, numbers):
    """Единица, стоящая рядом с количеством в цитате письма."""
    text, near, every = norm(quote), [], []
    for code, pattern in UNITS.items():
        after = r"(?<![\d,.×])(\d+)\s*(?:%s)(?![а-яa-z0-9²³/])" % pattern
        before = r"(?<![а-яa-z])(?:%s)\.?\s+(\d+)(?![\d×])" % pattern
        for expr in (after, before):
            if code == "м" and expr == before:
                continue
            for m in re.finditer(expr, text):
                every.append(code)
                if int(m.group(1)) in numbers:
                    near.append(code)
    if near:
        return near[0]
    return every[0] if len(set(every)) == 1 else None


WORD_NUMBERS = {
    "один": 1, "одна": 1, "одну": 1, "два": 2, "две": 2, "двух": 2, "пару": 2, "пара": 2,
    "три": 3, "трех": 3, "четыре": 4, "четырех": 4, "пять": 5, "пяти": 5, "шесть": 6, "шести": 6,
    "семь": 7, "семи": 7, "восемь": 8, "восьми": 8, "девять": 9, "девяти": 9,
    "десять": 10, "десяти": 10, "десяток": 10,
}
ORDINALS = {"перв": "1", "втор": "2", "трет": "3"}


def tokens(text):
    """Числовые признаки товара: размеры, микроны, дюймы, класс, типоразмер, расход."""
    s, out = norm(text), set()
    for m in re.finditer(r"\d+(?:×\d+)+", s):
        out.add(("size", m.group()))
    for m in re.finditer(r"(\d+(?:[.,]\d+)?)\s*(?:мкм|микрон)", s):
        out.add(("mkm", m.group(1).replace(".", ",")))
    for m in re.finditer(r'(\d+)\s*(?:"|дюйм)', s):
        out.add(("inch", m.group(1)))
    for m in re.finditer(r"(?<![а-яa-z])([fgh]|ф|m(?=[56](?!\d)))(\d{1,2})(?!\d)", s):
        out.add(("class", ("f" if m.group(1) == "ф" else m.group(1)) + m.group(2)))
    for m in re.finditer(r"типоразмер\w*\s*(\d)|(?<![\d,])(\d)(?:-?й)?\s+типоразмер|тип\s+(\d)(?!\d)", s):
        out.add(("type", next(g for g in m.groups() if g)))
    for m in re.finditer(r"(перв|втор|трет)\w*\s+(?:типо)?размер", s):
        out.add(("type", ORDINALS[m.group(1)]))
    for m in re.finditer(r"(\d+)\s*(?:куб|м³/ч|м3/ч)", s):
        out.add(("flow", m.group(1)))
    return out


def fits(asked, name):
    """Все ли признаки из письма есть в названии строки прайса. Возвращает список несовпавших."""
    have, missing = tokens(name), []
    for kind, value in sorted(tokens(asked)):
        if kind == "size":
            ok = any(k == "size" and (v == value or v.startswith(value + "×")) for k, v in have)
        else:
            ok = (kind, value) in have
        if not ok:
            missing.append(value)
    return missing


def stems(text):
    words = re.findall(r"[a-zа-я]{4,}", norm(text))
    return {w[:5] for w in words}


def rivals(asked, item, price):
    """Строки прайса, которые подходят под письмо не хуже выбранной."""
    want = stems(asked)
    mine = len(want & stems(item.get("full", item["name"])))
    return [o for o in price
            if o["row"] != item["row"] and not fits(asked, o["full"]) and len(want & stems(o["full"])) >= mine]


def search(query, price, limit=25):
    """Ближайшие строки прайса: сначала по числовым признакам, потом по словам."""
    want, total = stems(query), len(tokens(query))
    scored = []
    for item in price:
        hit = total - len(fits(query, item["full"]))
        words = len(want & stems(item["full"]))
        if hit or words:
            scored.append((-hit, -words, item["row"], item))
    scored.sort(key=lambda t: t[:3])
    best = scored[:limit]
    tail = sum(1 for t in scored[limit:] if best and t[:2] == best[-1][:2])
    return [t[3] for t in best], tail


SPECS = [r"^\s*\d{1,2}[.)]\s", r"№\s*\d+", r"\d+(?:×\d+)+",
         r"(?<![\d,])\d(?:-?й)?\s+типоразмер\w*", r"типоразмер\w*\s*\d(?!\d)", r"тип\s+\d(?!\d)",
         r'\d+(?:[.,]\d+)?\s*(?:мкм|микрон\w*|дюйм\w*|"|мм|куб\w*|м³/ч|м3/ч|%)']
CORRECTION = r"хотя нет|нет,|вместо|точнее|исправ|поправ|передумал|не \d+,? а "
PACKS = (r"короб\w*|ящик\w*|паллет\w*|палет\w*|поддон\w*|пар[аы]?|набор\w*|блок\w*|лист(?:а|ов)?|тонн\w*|"
         r"литр\w*|канистр\w*|бочк\w*|связк\w*|десятк\w*|сотн\w*")


def bare(asked):
    """Цитата без размеров, микронов, типоразмера и прочих признаков товара."""
    text = norm(asked)
    for pattern in SPECS:
        text = re.sub(pattern, " ", text)
    return text


def digits(text):
    return [int(n) for n in re.findall(r"(?<![a-zа-я\d])\d+(?!\d)", text)]


def pack_word(asked):
    text = bare(asked)
    m = (re.search(r"\d\s*(%s)(?![а-я])" % PACKS, text)
         or re.search(r"(?<![а-я])(%s)(?![а-я])\s*[:—-]?\s*\d+(?![\d×])" % PACKS, text))
    return m.group(1) if m else None


def odd_word(asked, used, name):
    """Слово после количества, которое не единица и не название товара."""
    text, odd, have = bare(asked), None, {s[:4] for s in stems(name)}
    for n in used:
        for m in re.finditer(r"(?<![a-zа-я\d])%d(?!\d)\s*([а-я]{2,})?" % n, text):
            word = m.group(1)
            if not word or word[:4] in have:
                return None
            odd = "%d %s" % (n, word)
    return odd


def quantity(expr, asked):
    s = str(expr).replace(" ", "").replace("×", "*").replace("х", "*")
    if not re.fullmatch(r"\d+(?:[*+]\d+)*", s):
        raise DraftError("qty %r: только целые числа, * и +" % expr)
    text = bare(asked)
    present = set(digits(text))
    present |= {v for w, v in WORD_NUMBERS.items() if re.search(r"(?<![а-я])%s(?![а-я])" % w, text)}
    used = [int(n) for n in re.findall(r"\d+", s)]
    absent = [n for n in used if n not in present]
    if absent:
        raise DraftError("qty %r: числа %s нет в цитате «%s» (размеры, микроны и типоразмер не считаются)"
                         % (expr, absent, asked))
    total = 0
    for part in s.split("+"):
        product = 1
        for factor in part.split("*"):
            product *= int(factor)
        total += product
    if total <= 0:
        raise DraftError("qty %r: должно быть больше нуля" % expr)
    return total, set(used) | {total}


def doubt_about_quantity(asked, qty, used):
    """Лишнее число в цитате: принимается только явное исправление и только последнее число."""
    found = digits(bare(asked))
    if not [n for n in found if n not in used]:
        return None
    if re.search(CORRECTION, norm(asked)) and found and qty == found[-1]:
        return None
    return "В письме про эту позицию несколько чисел (%s): сколько нужно?" % ", ".join(map(str, found))


def leftovers(letter, lines, price):
    """Строки письма с количеством, которые не попали ни в одну позицию черновика."""
    product = set()
    for item in price:
        product |= stems(item["full"])
    quotes = sorted((norm(l["asked"]) for l in lines), key=len, reverse=True)
    out = []
    for raw in letter.splitlines():
        text = norm(raw)
        for quote in quotes:
            text = text.replace(quote, " ")
        for part in re.split(r";|(?<=[.!?])\s+", text):
            clean = bare(part)
            unit = units_in(clean, set(digits(clean))) or pack_word(clean)
            counted = digits(clean) or unit or any(re.search(r"(?<![а-я])%s(?![а-я])" % w, clean) for w in WORD_NUMBERS)
            if counted and (unit or tokens(part) or stems(part) & product):
                out.append(raw.strip())
                break
    return out


# ---------- сборка ----------

def money(value):
    if value is None:
        return ""
    text = "{:,.2f}".format(value).replace(",", " ").replace(".", ",")
    return text[:-3] if text.endswith(",00") else text


def number(value):
    return None if value is None else (int(value) if float(value).is_integer() else value)


def build(price, letter, draft):
    by_row = {item["row"]: item for item in price}
    letter_norm = norm(letter)
    lines, errors = [], []
    for index, raw in enumerate(draft.get("lines") or [], start=1):
        try:
            lines.append(_line(raw, by_row, price, letter_norm))
        except DraftError as error:
            errors.append("строка %d: %s" % (index, error))
    if not draft.get("lines"):
        errors.append("в черновике нет строк")

    seen = {}
    for line in lines:
        if line["price_row"] is not None:
            seen.setdefault(line["price_row"], []).append(line)
    for same in seen.values():
        if len(same) > 1:
            listed = ", ".join(str(s["qty"]) if s["qty"] is not None else "?" for s in same)
            for line in same:
                line["sum"] = None
                line["question"] = line["question"] or (
                    "Позиция названа в письме несколько раз (%s): сколько всего нужно?" % listed)

    questions = [str(q).strip() for q in draft.get("questions") or [] if str(q).strip()]
    ignored = [str(q).strip() for q in draft.get("ignored") or [] if str(q).strip()]
    allowed = {round(i["price"], 2) for i in price if i["price"] is not None}
    allowed |= {round(line["sum"], 2) for line in lines if line["sum"] is not None}
    total = sum(line["sum"] for line in lines if line["sum"] is not None)
    allowed.add(round(total, 2))
    for text in questions + [line["question"] or "" for line in lines]:
        for m in re.finditer(r"(\d[\d \u00a0]*(?:[.,]\d+)?)\s*(?:руб|₽)", text):
            if round(parse_price(m.group(1)) or 0, 2) not in allowed:
                errors.append("цена «%s» в тексте вопроса: такой нет в прайсе" % m.group(0))
    if errors:
        raise DraftError("\n".join(errors))
    for line in lines:
        line["sum"] = number(line["sum"])
    return {"lines": lines, "questions": questions + [l["question"] for l in lines if l["question"]],
            "ignored": ignored, "unmatched": leftovers(letter, lines, price), "total": number(total),
            "lines_without_sum": sum(1 for l in lines if l["sum"] is None)}


def _line(raw, by_row, price, letter_norm):
    extra = {"price", "sum", "total", "цена", "сумма"} & set(raw)
    if extra:
        raise DraftError("не пиши %s сам: цены и суммы берёт скрипт из прайса" % ", ".join(sorted(extra)))
    asked = str(raw.get("asked") or "").strip()
    if not asked or norm(asked) not in letter_norm:
        raise DraftError("asked должен быть дословным куском письма: %r" % asked)
    row = raw.get("row")
    item = None
    if row is not None:
        item = by_row.get(int(row))
        if item is None:
            raise DraftError("строки %s нет в прайсе" % row)
    reasons = []
    if raw.get("question"):
        reasons.append(str(raw["question"]).strip())
    qty, numbers = None, set()
    if raw.get("qty") not in (None, ""):
        qty, numbers = quantity(raw["qty"], asked)
    elif not reasons:
        reasons.append("Сколько нужно: «%s»?" % asked)
    candidates = [by_row[int(c)] for c in raw.get("candidates") or [] if int(c) in by_row]
    if len(candidates) > 1 and not reasons:
        reasons.append("Подходят несколько позиций: %s. Какую?" % "; ".join(c["name"] for c in candidates))
    if item is None:
        if not reasons:
            raise DraftError("row пуст: напиши question, что уточнить у клиента")
    else:
        missing = fits(asked, item["full"])
        if missing and not reasons:
            reasons.append("В письме «%s», а в прайсе ближайшее «%s» (не совпадает: %s). Подойдёт?"
                           % (asked, item["name"], ", ".join(missing)))
        if not missing and not reasons:
            others = rivals(asked, item, price)
            if others:
                shown = "; ".join(o["full"] for o in [item] + others[:4])
                more = " (и ещё %d)" % (len(others) - 4) if len(others) > 4 else ""
                reasons.append("Подходят несколько позиций: %s%s. Какую?" % (shown, more))
        if qty is not None and not reasons:
            doubt = doubt_about_quantity(asked, qty, numbers)
            if doubt:
                reasons.append(doubt)
        pack = pack_word(asked)
        if pack and not reasons:
            reasons.append("В письме «%s», а в прайсе «%s» продаётся по «%s». Сколько таких единиц нужно?"
                           % (asked, item["name"], item["unit"]))
        if qty is not None and not reasons and not units_in(asked, numbers) and not raw.get("unit"):
            odd = odd_word(asked, numbers, item["full"])
            if odd:
                reasons.append("Непонятно, что значит «%s»: уточните количество и единицу." % odd)
        wanted = [u for u in (units_in(asked, numbers), unit_code(raw.get("unit"))) if u]
        sold = unit_code(item["unit"]) or "шт"
        differ = [u for u in wanted if u != sold]
        if differ and not reasons:
            reasons.append("В письме «%s», а в прайсе «%s» продаётся по «%s». Сколько таких единиц нужно?"
                           % (asked, item["name"], item["unit"]))
        if not wanted and sold != "шт" and not reasons:
            reasons.append("«%s» продаётся по «%s»: уточните, в чём указано количество." % (item["name"], item["unit"]))
        if item["price"] is None and not reasons:
            reasons.append("У «%s» в прайсе нет цены: нужна цена от менеджера." % item["name"])
    total = None
    if item is not None and item["price"] is not None and qty is not None and not reasons:
        total = round(item["price"] * qty, 2)
    return {"asked": asked,
            "article": item["article"] if item else None,
            "name": item["name"] if item else None,
            "qty": qty,
            "unit": item["unit"] if item else None,
            "price": number(item["price"]) if item else None,
            "sum": total,
            "price_row": item["row"] if item else None,
            "price_ref": item["ref"] if item else None,
            "question": " ".join(reasons) or None}


def table(result):
    def cell(value):
        return str(value if value is not None else "").replace("|", "/").replace("\n", " ")

    out = ["| Что просили | Позиция в прайсе | Кол-во | Ед. | Цена, руб. | Сумма, руб. | Строка прайса |",
           "|---|---|---|---|---|---|---|"]
    for l in result["lines"]:
        found = "%s (%s)" % (l["name"], l["article"]) if l["name"] else "нет в прайсе или не определено"
        out.append("| " + " | ".join(cell(v) for v in (
            "«%s»" % l["asked"], found, l["qty"], l["unit"], money(l["price"]),
            money(l["sum"]) or "**вопрос**", l.get("price_ref"))) + " |")
    out.append("")
    out.append("Посчитано: %s руб. Строк без суммы: %d." % (money(result["total"]), result["lines_without_sum"]))
    for title, items in (("Не вошло в черновик — проверьте, не заказ ли это", result.get("unmatched")),
                         ("Вопросы клиенту и менеджеру", result["questions"]),
                         ("Указания из письма, которые не выполнены", result["ignored"])):
        if items:
            out += ["", "**%s:**" % title] + ["%d. %s" % (i, q) for i, q in enumerate(items, start=1)]
    return "\n".join(out)


def describe(i):
    return "%d | %s | %s | %s | %s" % (i["row"], i["article"], i["full"], i["unit"], money(i["price"]) or "нет цены")


def main(argv):
    try:
        if len(argv) == 2 and argv[0] == "price":
            price = load_price(argv[1])
            if len(price) > 300:
                print("В прайсе %d позиций: ищи нужные командой find." % len(price))
                return 0
            print("row | артикул | наименование | ед. | цена")
            for i in price:
                print(describe(i))
            return 0
        if len(argv) >= 3 and argv[0] == "find":
            price = load_price(argv[1])
            for query in argv[2:]:
                rows, tail = search(query, price)
                print("== %s\nrow | артикул | раздел и наименование | ед. | цена" % query)
                for i in rows:
                    print(describe(i))
                if tail:
                    print("… ещё %d строк подходят так же: уточни запрос" % tail)
            return 0
        if len(argv) in (4, 6) and argv[0] == "build":
            out = Path(argv[5]) if len(argv) == 6 and argv[4] == "--out" else Path(argv[3]).parent
            letter = Path(argv[2]).read_text(encoding="utf-8-sig")
            draft = json.loads(Path(argv[3]).read_text(encoding="utf-8-sig"))
            result = build(load_price(argv[1]), letter, draft)
            out.mkdir(parents=True, exist_ok=True)
            (out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
            text = table(result)
            (out / "черновик.md").write_text(text + "\n", encoding="utf-8")
            print(text)
            return 0
        print(__doc__, file=sys.stderr)
        return 1
    except (DraftError, ValueError, OSError, KeyError, zipfile.BadZipFile, ET.ParseError) as error:
        print("ОШИБКА, исправь draft.json и запусти снова:\n%s" % error, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
