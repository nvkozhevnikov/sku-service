"""Result codes of a price position and of a write, with Russian text (ТЗ E2.1 §8, §9)."""
from __future__ import annotations

NEEDS, BLOCKED, UNCHANGED, REVIEW, READY = "needs_match", "blocked", "unchanged", "review", "ready"
BUCKETS = (NEEDS, BLOCKED, UNCHANGED, REVIEW, READY)
BUCKET_LABELS = {NEEDS: "Требуют сопоставления", BLOCKED: "Исключены по другой причине", UNCHANGED: "Цена не изменилась",
                 REVIEW: "Нужно отдельное подтверждение", READY: "Готовы к изменению"}

# code -> (bucket, text)
ROW_CODES: dict[str, tuple[str, str]] = {
    "NEEDS_MATCH": (NEEDS, "нет подтверждённой связи с карточкой сайта"),
    "NEEDS_OFFER_MATCH": (NEEDS, "связан только родитель, а продаются исполнения: нужна связь с конкретным ТП"),
    "MATCH_AMBIGUOUS": (NEEDS, "связь спорная или ведёт к нескольким карточкам"),
    "TARGET_NOT_FOUND": (BLOCKED, "карточки с этим ID нет на сайте"),
    "TARGET_INACTIVE": (BLOCKED, "карточка на сайте неактивна"),
    "PARENT_MISMATCH": (BLOCKED, "ТП на сайте принадлежит другому товару"),
    "TARGET_SHARED": (BLOCKED, "несколько позиций источника с разными ценами ведут на одну карточку"),
    "SOURCE_CONFLICT": (BLOCKED, "источники дают разные цены, приоритет не утверждён"),
    "LOWER_PRIORITY": (BLOCKED, "цену этой карточки ведёт источник с более высоким приоритетом"),
    "PRIORITY_SOURCE_NO_PRICE": (BLOCKED, "у источника с более высоким приоритетом сейчас нет годной цены: автоматической замены нет"),
    "EXTERNAL_WRITER": (BLOCKED, "цену пишет внешний импорт"),
    "OWNER_HOLD": (BLOCKED, "владелец цены не определён (HOLD)"),
    "MANUAL_LOCK": (BLOCKED, "ручной запрет на карточку"),
    "SITE_DRIFT": (BLOCKED, "цену на сайте изменил кто-то другой после нашей записи"),
    "UNCERTAIN_PENDING": (BLOCKED, "прошлая запись по этой карточке не сверена"),
    "DUPLICATE_DIFFERENT_MODELS": (BLOCKED, "под одним артикулом в прайсе стоят разные станки, и название карточки не говорит, какой из них её: уточните артикул у поставщика"),
    "NO_PRICE": (BLOCKED, "в источнике нет годной цены"),
    "PRICE_NOT_EXACT": (BLOCKED, "цена «от», диапазон или «по запросу»"),
    "STALE_SOURCE": (BLOCKED, "наблюдение цены старше срока свежести"),
    "PARTIAL_SOURCE": (BLOCKED, "позиция получена в неполном запуске"),
    "UNKNOWN_CURRENCY": (BLOCKED, "валюта неизвестна или не разрешена правилом"),
    "FX_STALE": (BLOCKED, "нет действующего курса ЦБ"),
    "NO_PRICE_RULE": (BLOCKED, "для источника не подтверждены тип цены или НДС"),
    "MISSING_BASE_PRICE": (BLOCKED, "на сайте нет записи цены BASE"),
    "AMBIGUOUS_BASE_PRICE": (BLOCKED, "на сайте несколько записей BASE или диапазон количества"),
    "SITE_CURRENCY": (BLOCKED, "цена на сайте не в рублях"),
    "AMBIGUOUS_REGIONAL_PRICE": (BLOCKED, "запись MSK или SPB неоднозначна: несколько записей, диапазон или не рубли"),
    "SKIP_UNCHANGED": (UNCHANGED, "цена совпадает"),
    "BELOW_NOISE": (UNCHANGED, "изменение меньше порога, который выбрал оператор"),
    "THRESHOLD_REVIEW": (REVIEW, "изменение больше порога"),
    "LINK_DIFFERS": (REVIEW, "карточка найдена по артикулу, а старая связь SKU ведёт на другую"),
    "FIRST_PRICE": (REVIEW, "цены на сайте ещё нет: SKU создаст первую цену BASE"),
    "REGIONAL_DIFFERS": (REVIEW, "MSK или SPB сейчас не равны BASE: после записи все цены станут одинаковыми"),
    "READY": (READY, "готово к изменению"),
}

# Results of a write.
RESULT_CODES = {
    "APPLIED_VERIFIED": "записано и проверено чтением", "ALREADY_APPLIED": "на сайте уже нужная цена",
    "STALE_SITE": "цена на сайте изменилась после плана", "STALE_PLAN": "источник, связь или правило изменились после плана",
    "REST_ERROR": "сайт отказал", "UNCERTAIN": "результат записи неизвестен: нужна сверка", "NOT_APPLIED": "сверка: запись не прошла",
    "PARTIAL": "записана только часть цен карточки: верните прежние цены или проверьте цены заново",
    "NOT_ATTEMPTED": "до пункта не дошли: запуск остановлен", "NOT_SELECTED": "не выбран при подтверждении",
    "TARGET_BUSY": "карточку сейчас меняет другой запуск", "SIDE_EFFECT": "вместе с BASE изменилась другая цена: запуск остановлен",
    "PARENT_CHANGED": "у основной карточки изменились варианты или их наличие после плана", "PARENT_FOLLOWED": "сайт сам обновил цену основной карточки",
    "ROLLBACK_CONFLICT": "цену уже поменял кто-то другой: откат не выполнен", "MISSING_BASE_PRICE": "записи BASE нет",
    "AMBIGUOUS_BASE_PRICE": "запись BASE неоднозначна", "TARGET_INACTIVE": "карточка неактивна", "TARGET_NOT_FOUND": "карточки нет",
    "SITE_CURRENCY": "цена на сайте не в рублях", "PARENT_MISMATCH": "ТП у другого товара", "NEEDS_OFFER_MATCH": "у товара есть ТП",
    "MANUAL_LOCK": "ручной запрет", "EXTERNAL_WRITER": "цену пишет внешний импорт", "OWNER_HOLD": "владелец цены не определён",
}

# Reasons that stop a run or refuse it before the first write.
STOP_CODES = {
    "WRITE_DISABLED": "запись выключена переключателем сервера", "TARGET_DISABLED": "цель выключена в панели",
    "RULE_STOPPED": "профиль остановлен", "RULE_NOT_REST": "профиль не в режиме REST", "RULE_CHANGED": "правило изменилось после плана",
    "OWNER_HOLD": "владение ценами не передано SKU", "EXTERNAL_WRITER": "канал поставщика в режиме внешнего импорта",
    "PLAN_EXPIRED": "срок подтверждения плана истёк", "PLAN_NOT_APPROVED": "план не подтверждён",
    "SECRET_MISSING": "на сервере нет файла вебхука", "SECRET_INVALID": "файл вебхука не подходит к цели",
    "SECRET_SAME_AS_READ": "вебхук записи совпадает с вебхуком чтения", "BASE_TYPE_UNCONFIRMED": "тип цены BASE не подтверждён",
    "PERMISSION_EXPIRED": "разрешение автозаписи не действует", "AUTH_ERROR": "сайт отказал в правах", "RATE_LIMIT": "сайт ограничил частоту",
    "SITE_UNAVAILABLE": "сайт недоступен", "TOO_MANY_ERRORS": "ошибок подряд больше предела", "UNCERTAIN": "результат записи неизвестен",
    "SIDE_EFFECT": "изменилась другая цена", "PARENT_NOT_UPDATED": "сайт не обновил цену основной карточки, хотя должен был",
    "PARTIAL": "карточка записана не полностью", "INTERRUPTED": "исполнитель был прерван", "INTERNAL": "внутренняя ошибка",
}
# Whole-plan blockers: a plan with one of them cannot be approved.
PLAN_BLOCKERS = {
    "NO_ROWS": "в источнике нет активных позиций", "ROWS_DROP": "число позиций резко упало",
    "MASS_CHANGE": "меняется слишком большая доля сопоставленных позиций", "NO_SNAPSHOT": "нет готового снимка источника",
    "NO_PRICE_RULE": "не заполнены тип цены, НДС или пороги правила", "FX_UNAVAILABLE": "курс ЦБ не получен",
}
# What the schedule did with a plan in the automatic mode.
AUTO_CODES = {"QUEUED": "зелёные пункты отправлены на запись", "NOTHING_TO_DO": "менять нечего",
              "AUTO_LIMIT": "изменений больше предела: ничего не записано, план ждёт человека", "PERMISSION_EXPIRED": STOP_CODES["PERMISSION_EXPIRED"]}


def bucket(code: str) -> str:
    return ROW_CODES[code][0]


def text(code: str | None) -> str:
    if not code:
        return ""
    if code in ROW_CODES:
        return ROW_CODES[code][1]
    return RESULT_CODES.get(code) or STOP_CODES.get(code) or PLAN_BLOCKERS.get(code) or AUTO_CODES.get(code) or code
