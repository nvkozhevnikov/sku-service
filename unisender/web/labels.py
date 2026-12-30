"""Russian texts of the page."""

OUTCOMES = {
    "CANDIDATE_911": "Подходит для №911 (публичная почта)", "CANDIDATE_912": "Подходит для №912 (прочие домены)",
    "NOOP": "Уже в нужном списке", "NOOP_MISMATCH": "В другом целевом списке",
    "SUPPRESSED_GLOBAL": "Запрет: отписан от всех рассылок", "SUPPRESSED_LIST": "Запрет: отписан от списка",
    "SUPPRESSED_COMPLAINT": "Запрет: возможная жалоба на спам", "SUPPRESSED_BLOCK": "Запрет: заблокирован",
    "SUPPRESSED_MANUAL": "Запрет: отключён или удалён из цели",
    "HOLD_STATUS": "Ждёт: статус не «активен»", "HOLD_CONSENT": "Ждёт: нет подтверждения подписки",
    "HOLD_DELIVERY": "Ждёт: письма не доходят", "HOLD_IDENTITY": "Ждёт: нет пригодного адреса",
    "HOLD_UNKNOWN": "Ждёт: непонятные данные", "HOLD_ROLE_BASED": "Ждёт: общий адрес компании",
    "HOLD_INTERNAL": "Ждёт: собственный домен", "HOLD_DECISION": "Ждёт решения администратора",
    "REVIEW_RECONSENT": "Проверить: новое согласие после отказа", "REVIEW_DUPLICATE": "Проверить: один адрес у двух контактов",
    "REVIEW_REAPPEARED": "Проверить: адрес вернулся под другим ID", "REVIEW_CONFLICT": "Проверить: контакт в обоих списках",
}
REASONS = {
    "UNSUBSCRIBED_ALL": "Отписан от всех рассылок", "UNSUBSCRIBED_LIST": "Отписан от №2 или целевого списка",
    "UNSUBSCRIBED_OTHER_LIST": "Отписан только от постороннего списка", "SPAM_FOLDER": "Код spam_folder",
    "BLOCKED": "Заблокирован", "DISABLED": "Контакт отключён", "REMOVED": "Удалён из целевого списка",
    "NEW_CONSENT_AFTER_REFUSAL": "Подписка или подтверждение новее отказа", "REMOVAL_WAITS_FOR_ADMIN": "Пропал из цели, нужно решение",
    "UNKNOWN_STATUS": "Неизвестный или пустой статус", "EXCLUDED_FROM_LIST": "Есть отметка об исключении из списка",
    "UNREADABLE_LISTS": "Не читается перечень списков", "UNREADABLE_DATE": "Не читается дата",
    "NO_VALID_ADDRESS": "Адрес пустой или неверный", "SOURCE_LIST_ON_PHONE_ONLY": "В №2 только телефон",
    "SAME_ADDRESS_TWO_CONTACTS": "Одинаковый адрес у двух ID", "ADDRESS_WAS_MEMBER_UNDER_OTHER_ID": "Раньше был в цели под другим ID",
    "IN_BOTH_TARGETS": "Стоит в №911 и №912", "IN_RIGHT_TARGET": "Список соответствует домену", "IN_OTHER_TARGET": "Список не соответствует домену",
    "SPAM_REJECTED": "Отклонён как спам", "UNREACHABLE": "Адрес недоступен", "TEMP_UNREACHABLE": "Временно недоступен",
    "MAILBOX_FULL": "Ящик переполнен", "STATUS_NEW": "Статус «новый»", "STATUS_INVITED": "Статус «приглашён»", "STATUS_INACTIVE": "Статус «неактивен»",
    "NO_CONFIRM_TIME": "Нет времени подтверждения", "NO_CONSENT_BASIS": "Нет записи об основании", "OWN_DOMAIN": "Домен компании",
    "ROLE_NAME": "Общее имя ящика", "PUBLIC_DOMAIN": "Публичный почтовый домен", "OTHER_DOMAIN": "Прочий домен",
}
REFUSAL_REASONS = {**REASONS, "UNSUBSCRIBED_LIST": "Отписан от списка"}
RUN_STATES = {"queued": "В очереди", "running": "Выполняется", "complete": "Завершён", "stopped": "Остановлен"}
TRIGGERS = {"manual": "вручную", "schedule": "по расписанию"}
PATHS = {"N": "SKU только показывает", "S": "сценарий UniSender", "W": "запись из SKU"}
DECISIONS = {
    "ROWS_DROP": ("Выгрузка стала заметно меньше", (("accept_rows", "База правда уменьшилась. Принять новое число"), ("retry", "Это сбой. Оставить прежнее число и повторить"))),
    "MASS_REMOVAL": ("Из целевого списка пропало много контактов", (("create_refusals", "Это чистка. Создать запреты"), ("ignore", "Это ошибка. Запреты не создавать"))),
    "RESTORED": ("База SKU могла вернуться из старой копии", (("confirmed", "Новый проход выполнен. Данные проверены"),)),
}
EVENTS = {
    "connected": "Подключение", "connect": "Подключение", "connect_refused": "Подключение отклонено", "key_replaced": "Замена ключа API",
    "check": "Проверка связи", "disconnected": "Отключение", "disconnect": "Отключение", "run_requested": "Запуск прохода", "run": "Запуск прохода",
    "schedule": "Расписание", "decision": "Решение", "resolve": "Решение", "refusal_cancelled": "Отмена запрета", "cancel_refusal": "Отмена запрета",
}
