"""Operator view over saved collection evidence, including historic runs."""

from .presentation import collection_issue_message, job_message
from .source_resume import MANUAL_HTTP_TRANSIENT
from .transport_diagnostics import MANUAL_DISCONNECT, MANUAL_TIMEOUT, MANUAL_TLS_EOF, technical_code


NETWORK_ACTION = 'Проверьте доступность сайта. После обработки очереди воспользуйтесь кнопкой «Повторить отложенные карточки», если она доступна.'
ADMIN_ACTION = 'Передайте администратору номер запуска и код из журнала.'
ADMIN_ACTION_NO_CODE = 'Передайте администратору номер запуска.'
IDENTITY_ACTION = 'Откройте адрес у поставщика и сверьте товар с сохранённой карточкой. Подтвердите новый адрес или сопоставление вручную.'
RULES_ACTION = 'Проверьте правила сайта и настройки источника. Запрещённые адреса оставьте вне сбора.'
REQUEST_STAGES = {'product': 'Запрос карточки', 'robots': 'Правила сайта', 'discovery': 'Запрос каталога'}
PROBLEM_MESSAGES = {
    'ROBOTS_DISALLOW': 'Адрес запрещён правилами сайта. Запрос к нему не отправлен.',
    'CROSS_HOST_REDIRECT_FORBIDDEN': 'Сайт предложил переход на другой домен. Переход заблокирован.',
    'SOURCE_BLOCKED_INTERSTITIAL': 'Вместо страницы сайт показал проверку доступа.',
    'SOURCE_NETWORK_CIRCUIT_OPEN': 'После серии сетевых сбоев сбор остановлен. Очередь сохранена.',
    'SQL_COMMIT_NOT_PROVEN': 'Не удалось подтвердить сохранение карточки в базе.',
    'PRODUCT_BATCH_BUDGET': 'Исчерпан лимит запросов для этого запуска.',
    'DISCOVERY_PAGE_BUDGET': 'Исчерпан лимит страниц каталога для этого запуска.',
    'OPERATOR_STOP': 'Сбор остановлен вручную.',
}
CARD_ACTIONS = {
    MANUAL_TIMEOUT: NETWORK_ACTION,
    MANUAL_DISCONNECT: NETWORK_ACTION,
    MANUAL_HTTP_TRANSIENT: NETWORK_ACTION,
    MANUAL_TLS_EOF: 'Передайте администратору адрес для проверки защищённого соединения.',
    'identity': IDENTITY_ACTION,
    'matching': IDENTITY_ACTION,
    'parse': 'Откройте страницу у поставщика. Если товар на месте, передайте адрес администратору для проверки разбора карточки.',
    'page_role': 'Проверьте адрес карточки. Для обнаружения товаров используйте «Поиск новых товаров», если он доступен для этого источника.',
    'manual_out_of_scope_redirect': 'Проверьте, куда поставщик перенёс карточку, и подтвердите новый адрес вручную.',
    'manual_stop_interrupted': 'Сверьте результат прерванного запроса. Используйте «Продолжить сбор», когда панель подтвердит очередь.',
}


def problem_action(reason):
    code = technical_code(reason) or ''
    if code in {'HTTP_404', 'HTTP_410'}:
        return 'Проверьте, перенёс ли поставщик товар на другой адрес. Подтвердите замену вручную.'
    if code in {'SOURCE_BLOCKED_HTTP_429', 'SOURCE_RETRY_AFTER_HTTP_503', 'HTTP_429', 'HTTP_503'}:
        return 'Дождитесь окончания паузы, которую запросил сайт. Проверьте доступность перед продолжением.'
    if code in {'SOURCE_BLOCKED_HTTP_403', 'SOURCE_BLOCKED_INTERSTITIAL', 'HTTP_403'} or 'ROBOTS' in code:
        return RULES_ACTION
    if code == 'CROSS_HOST_REDIRECT_FORBIDDEN':
        return CARD_ACTIONS['manual_out_of_scope_redirect']
    if code in {'SOURCE_NETWORK_CIRCUIT_OPEN', 'SOURCE_CARD_HTTP_FAILED', 'SOURCE_NETWORK_RETRY_OUTSIDE_WINDOW'} or code.startswith('HTTP_5'):
        return NETWORK_ACTION
    if 'UNCERTAIN' in code or 'SQL' in code or 'CHECKPOINT' in code or 'ARCHIVE' in code:
        return 'Попросите администратора сверить сохранённые ответы, очередь и записи в базе перед продолжением.'
    return ADMIN_ACTION if code else ADMIN_ACTION_NO_CODE


def problem_message(reason):
    return PROBLEM_MESSAGES.get(technical_code(reason)) or job_message(reason)


def network_explanation(error_type):
    return {
        'gaierror': 'Не удалось найти сетевой адрес сайта.',
        'SSLCertVerificationError': 'Не удалось проверить сертификат сайта.',
        'SSLError': 'Не удалось установить защищённое соединение с сайтом.',
        'SSLEOFError': 'Защищённое соединение оборвалось.',
        'RemoteDisconnected': 'Соединение оборвалось до получения ответа.',
        'ConnectionResetError': 'Соединение оборвалось до получения полного ответа.',
        'UnfollowedProductRedirect': 'Сайт предложил перейти за пределы разрешённого списка адресов.',
    }.get(error_type) or job_message(error_type) or 'Запрос завершился сетевой ошибкой.'


def stop_summary(item, runtime, resume, resume_blocked):
    metadata = item.get('metadata') or {}
    reason = metadata.get('termination_reason') or runtime.get('termination_reason') or metadata.get('failure')
    if reason == 'SOURCE_CARD_HTTP_FAILED' and (runtime.get('request_metrics') or {}).get('circuit_breaker_trips'):
        reason = 'SOURCE_NETWORK_CIRCUIT_OPEN'
    if not reason and item.get('manual_job_expired') and item.get('status') == 'running':
        reason = 'ORCHESTRATOR_LEASE_EXPIRED_UNCERTAIN_RESULT'
    if not reason and item.get('status') not in {'failed', 'stale_failed'}:
        return None
    message = problem_message(reason) or 'Сбор остановлен. Причина не подтверждена в сохранённых данных.'
    action = problem_action(reason)
    if reason in {'SOURCE_CARD_ERROR_THRESHOLD', 'SOURCE_IDENTITY_MASS_FAILURE'}:
        message = 'Сбор остановлен по порогу ошибок карточек.'
        action = 'Сначала проверьте повторяющиеся причины в журнале.'
    elif reason and ('SQL' in str(reason) or 'CHECKPOINT' in str(reason) or 'ARCHIVE' in str(reason)):
        message = PROBLEM_MESSAGES.get(technical_code(reason),
            'Не удалось подтвердить сохранение результатов или сверить очередь. Сбор остановлен.')
        action = problem_action(reason) if technical_code(reason) else (
            'Попросите администратора сверить сохранённые ответы, очередь и записи в базе перед продолжением.')
    elif reason in {'MAX_RUN_DURATION_EXCEEDED', 'PRODUCT_BATCH_BUDGET', 'DISCOVERY_PAGE_BUDGET', 'OPERATOR_STOP'}:
        action = 'Проверьте сохранённую очередь.'
    if resume and reason in {'SOURCE_CARD_ERROR_THRESHOLD', 'SOURCE_IDENTITY_MASS_FAILURE', 'MAX_RUN_DURATION_EXCEEDED',
                             'PRODUCT_BATCH_BUDGET', 'DISCOVERY_PAGE_BUDGET', 'OPERATOR_STOP'}:
        action += ' Нажмите «Продолжить сбор», чтобы обработать оставшиеся адреса.'
    elif resume_blocked:
        action += ' Сначала устраните причину блокировки продолжения, указанную ниже.'
    return {'message': message, 'action': action, 'code': technical_code(reason)}


def journal_rows(item, runtime):
    for receipt in runtime.get('quarantined') or ():
        isolation = receipt.get('isolation') or {}
        reason = isolation.get('reason')
        evidence = receipt.get('original_capture_metadata') or receipt.get('http_evidence') or {}
        yield {'stage': 'Карточка', 'message': collection_issue_message(receipt),
               'action': CARD_ACTIONS.get(isolation.get('category')) or problem_action(reason),
               'url': receipt.get('url'), 'at': evidence.get('observed_at'),
               'code': technical_code(reason),
               'linked_id': (isolation.get('rejection_proof') or {}).get('sterbrust_product_id')}
    for url in runtime.get('skipped_pagination_sections') or ():
        yield {'stage': 'Каталог', 'message': 'Пропущены дополнительные страницы раздела. Полнота обхода не подтверждена.',
               'action': RULES_ACTION, 'url': url, 'code': 'DISCOVERY_PAGINATION_SKIPPED'}
    for issue in runtime.get('request_issues') or ():
        status = issue.get('status')
        error_type = issue.get('error_type')
        reason = f'HTTP_{status}' if type(status) is int else technical_code(issue.get('reason'))
        if reason:
            message = problem_message(reason) or 'Запрос отклонён. Подробности указаны кодом ошибки.'
            action = problem_action(reason)
        else:
            message = network_explanation(error_type)
            action = CARD_ACTIONS['manual_out_of_scope_redirect'] if error_type == 'UnfollowedProductRedirect' else NETWORK_ACTION
        yield {'stage': REQUEST_STAGES.get(issue.get('scope'), 'Запрос к сайту'),
               'message': message, 'action': action,
               'url': issue.get('url'), 'at': issue.get('at'), 'http_status': status,
               'retry_after': issue.get('retry_after'), 'code': technical_code(reason)}
    for issue in runtime.get('transport_errors') or ():
        wire = issue.get('wire_outcome')
        if 'request_issues' in runtime and wire not in {'NOT_DISPATCHED', 'RESPONSE_AVAILABLE'}:
            continue
        exception = issue.get('original_exception') or {}
        if isinstance(exception.get('reason'), dict):
            exception = exception['reason']
        yield {'stage': REQUEST_STAGES.get(issue.get('request_scope'), 'Запрос к сайту'),
               'message': 'Запрос не был отправлен.' if wire == 'NOT_DISPATCHED' else network_explanation(exception.get('type')),
               'action': ADMIN_ACTION if wire == 'NOT_DISPATCHED' else NETWORK_ACTION,
               'url': issue.get('url')}
    saved_errors = [(entry.get('reason'), entry.get('type'), entry.get('url'), None)
                    for entry in runtime.get('error_details') or ()]
    saved_errors.extend((entry.get('message'), entry.get('error_type'), entry.get('url'), entry.get('created_at'))
                        for entry in item.get('errors') or ())
    for reason, error_type, url, at in saved_errors:
        code = technical_code(reason) or technical_code(error_type)
        yield {'stage': 'Обработка', 'message': problem_message(code) or job_message(reason) or 'Ошибка обработки. Точная причина не подтверждена.',
               'action': problem_action(code), 'code': code,
               'url': url, 'at': at}
