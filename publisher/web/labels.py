"""Russian labels of the channel pages."""
FILE_STATUS = {
    "PENDING": "Ждёт разбора", "PROCESSING": "Разбирается", "INGESTED": "Загружена",
    "STRUCTURE_CHANGED": "Структура изменилась", "NEEDS_PROFILE": "Нужен утверждённый профиль",
    "AWAITING_DECISION": "Ждёт решения оператора", "FAILED": "Ошибка",
}
KIND = {"SITE_CRAWL": "Парсинг сайта", "HTTP_FEED": "Фид по ссылке", "FILE_DRIVE": "Файл на диске или в Google",
        "FILE_EMAIL": "Письмо с вложением (заготовка)", "MANUAL_UPLOAD": "Ручная загрузка", "API": "API (заготовка)"}
CONNECTOR = {"http_feed": "HTTP-фид", "yandex_disk": "Яндекс.Диск (публичная ссылка)", "google_sheet": "Google-таблица",
             "manual_upload": "Загрузка в панели"}
WRITER_MODE = {"external": "external: пишет KDA или esol, SKU только сверяет",
               "file_target": "file_target: SKU готовит файл KDA",
               "publisher": "publisher: публикатор по REST"}
PRICE_TYPE = {"RRP": "РРЦ", "retail": "розница", "wholesale": "опт", "dealer": "Dealer (цена дилера)", "promo": "акция",
              "unknown": "не указан"}
FREQUENCY = {1: "каждый час", 24: "раз в сутки", 168: "раз в неделю", 336: "раз в 2 недели", None: "по требованию"}
REASON = {
    "TOO_MANY_REJECTED": "Больше 5% строк не разобрано. Проверьте файл и профиль.",
    "ROWS_COUNT_CHANGED": "Число строк изменилось больше чем на 30% к прошлой версии.",
    "STRUCTURE_CHANGED": "Заголовки или типы колонок не совпали с утверждённым профилем. Загрузка остановлена.",
    "NEEDS_PROFILE": "Профиль файла не утверждён.",
}
