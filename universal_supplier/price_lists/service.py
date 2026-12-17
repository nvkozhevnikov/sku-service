"""Price-list run orchestration (ТЗ V5 §6, §10–§12).

fetch/upload -> store source -> parse -> CBR rate -> site snapshot (read only)
-> supplier parse -> merge -> files -> run row.  Never writes to the site.
A failed run never replaces the previous READY run.
"""
from __future__ import annotations

import hashlib
import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable

from .catalog import SnapshotProvider
from .fetch import FetchError, google_sheet_url
from .fx import CbrRateProvider, FxError, FxRate, MOSCOW, moscow_today
from .generic import GenericProfile, load_profile
from .generic_service import GENERIC_TRIGGER_LABELS, GenericMixin, PriceWizardError
from .merge import MergeResult, merge
from .output import build_kda, build_summary, kda_content_digest
from .parse import BatchBlocked, ParseResult, parse_sheets
from .profile import KAMI_GOOGLE_SHEET_ID, KAMI_PROFILE, PriceProfile, normalize_sheet_name
from .site_reader import SiteReadError, snapshot_to_json
from .store import FileStorage, ProfileBusy
from .workbook import WorkbookError, read_sheets

LOGGER = logging.getLogger(__name__)
STATUS_LABELS = {"RUNNING": "Выполняется", "READY": "Готов", "BLOCKED": "Заблокирован",
                 "FETCH_FAILED": "Ошибка получения", "FAILED": "Ошибка обработки"}
TRIGGER_LABELS = {"fetch": "Получение из Google", "upload": "Загрузка файла", "reprocess": "Повторная обработка",
                  "reprocess_new_rate": "Повторная обработка с курсом на сегодня", "schedule": "Утренняя подготовка",
                  **GENERIC_TRIGGER_LABELS}


class PriceListError(RuntimeError):
    pass


def _uid(user_id):
    return user_id or None  # 0 = local/test user, not an app_users row


class PriceListService(GenericMixin):
    def __init__(self, store, storage: FileStorage, *, google_fetch: Callable[[str], bytes],
                 cbr_transport: Callable[[str], bytes], site_reader_factory: Callable[[PriceProfile], object | None],
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 catalog_reader_factory: Callable[[], object | None] | None = None,
                 yandex_list: Callable[[str], list] | None = None, yandex_fetch: Callable[..., bytes] | None = None,
                 url_fetch: Callable[[str], bytes] | None = None, resolver=None):
        import socket
        self.store = store
        self.storage = storage
        self.google_fetch = google_fetch
        self.cbr_transport = cbr_transport
        self.site_reader_factory = site_reader_factory
        self.now = now
        self.catalog_reader_factory = catalog_reader_factory
        self.yandex_list = yandex_list
        self.yandex_fetch = yandex_fetch
        self.url_fetch = url_fetch
        self.resolver = resolver or socket.getaddrinfo
        self.snapshots = SnapshotProvider(store, storage, lambda: catalog_reader_factory() if catalog_reader_factory else None, now=lambda: self.now())

    # ------------------------------------------------------------ profiles
    def ensure_default_profiles(self) -> None:
        self.store.ensure_profile(KAMI_PROFILE, "google_sheets", KAMI_GOOGLE_SHEET_ID)

    def profile_row(self, code: str) -> dict:
        row = self.store.profile(code)
        if not row:
            raise PriceListError("Профиль не найден")
        return row

    def update_profile(self, code: str, user_id, reason: str, **changes) -> int:
        row = self.profile_row(code)
        profile = PriceProfile.from_dict(row["config"]).with_changes(**changes)
        version_id = self.store.save_version(row["id"], profile, _uid(user_id), reason)
        self.store.audit(_uid(user_id), "PRICE_PROFILE_VERSION_SAVED", row["id"],
                         {"profile": code, "version_id": version_id, "changes": {k: str(v) for k, v in changes.items()}, "reason": reason})
        return version_id

    # ------------------------------------------------------------ triggers
    def fetch_and_process(self, code: str, user_id=None, trigger: str = "fetch") -> dict:
        row = self.profile_row(code)
        if row["source_kind"] in ("yandex_disk", "url"):
            return self._fetch_generic(row, user_id, trigger)
        if row["source_kind"] != "google_sheets":
            raise PriceListError("У профиля нет облачного источника")
        start = self.store.start_run(row["id"], trigger, _uid(user_id), moscow_today(self.now()), now=self.now())
        try:
            body = self.google_fetch(row["source_ref"])
        except FetchError as error:
            self.store.finish_run(start.run_id, "FETCH_FAILED", error_code=error.code, error_detail=str(error)[:500])
            return self.store.run(start.run_id)
        except Exception as error:  # noqa: BLE001 - recorded, previous READY stays
            self.store.finish_run(start.run_id, "FETCH_FAILED", error_code="FETCH_ERROR", error_detail=type(error).__name__)
            return self.store.run(start.run_id)
        return self._process(start, row, body, "google_sheets.xlsx", user_id)

    def upload_and_process(self, code: str, filename: str, body: bytes, user_id=None) -> dict:
        row = self.profile_row(code)
        start = self.store.start_run(row["id"], "upload", _uid(user_id), moscow_today(self.now()), now=self.now())
        safe_name = "".join(ch for ch in (filename or "upload.xlsx") if ch.isalnum() or ch in "._- ")[:120] or "upload.xlsx"
        return self._process(start, row, body, safe_name, user_id)

    def reprocess(self, code: str, run_id: int, user_id=None, *, new_rate: bool = False) -> dict:
        row = self.profile_row(code)
        parent = self.store.run(run_id)
        if not parent or parent["profile_id"] != row["id"] or not parent.get("source_sha256"):
            raise PriceListError("Запуск без исходника нельзя обработать заново")
        source = self.store.run_files(run_id).get("source")
        if not source:
            raise PriceListError("Исходник запуска не найден")
        body = self.storage.read(source["storage_name"], source["sha256"])
        frozen = None if new_rate or not parent.get("fx") else FxRate.from_dict(parent["fx"])
        run_date = moscow_today(self.now()) if new_rate or not frozen else parent["run_date"]
        start = self.store.start_run(row["id"], "reprocess_new_rate" if new_rate else "reprocess", _uid(user_id),
                                     run_date, parent_run_id=run_id, now=self.now())
        return self._process(start, row, body, parent.get("source_name") or source["filename"], user_id, frozen_rate=frozen)

    # ------------------------------------------------------------ processing
    def _write(self, run_id: int, kind: str, filename: str, body: bytes, ext: str | None = None) -> None:
        storage_name, sha256, size = self.storage.write(run_id, kind, body, ext)
        self.store.add_file(run_id, kind, filename, storage_name, sha256, size)

    def _process(self, start, row: dict, body: bytes, source_name: str, user_id, *, frozen_rate: FxRate | None = None,
                 context: dict | None = None, recipe_override: dict | None = None, mode: str = "full",
                 snapshot_age=None) -> dict:
        run_id, profile = start.run_id, start.profile
        try:
            if isinstance(profile, GenericProfile):
                return self._process_generic(run_id, start.version_id, profile, row, body, source_name, user_id, context=context,
                                             recipe_override=recipe_override, mode=mode, snapshot_age=snapshot_age)
            return self._process_inner(run_id, start.version_id, profile, row, body, source_name, user_id, frozen_rate)
        except Exception as error:  # noqa: BLE001 - any failure is a FAILED run, previous READY stays
            LOGGER.exception("price_list_run_failed run_id=%s", run_id)
            current = self.store.run(run_id)
            if current and current["status"] == "RUNNING":
                self.store.finish_run(run_id, "FAILED", error_code=type(error).__name__, error_detail=str(error)[:500])
            return self.store.run(run_id)

    def _process_inner(self, run_id, version_id, profile: PriceProfile, row, body, source_name, user_id, frozen_rate):
        now = self.now()
        sha = hashlib.sha256(body).hexdigest()
        self.store.set_source(run_id, source_name, sha)
        self._write(run_id, "source", source_name, body)
        try:
            sheets, names = read_sheets(body, set(profile.sheets), normalize=normalize_sheet_name)
        except WorkbookError as error:
            self.store.finish_run(run_id, "FAILED", error_code=error.code, error_detail=str(error)[:500])
            return self.store.run(run_id)
        blockers: list[tuple[str, str]] = []
        warnings: list[tuple[str, str]] = []
        try:
            parsed: ParseResult = parse_sheets(sheets, names, profile)
        except BatchBlocked as error:
            self.store.finish_run(run_id, "BLOCKED", blockers=[[error.code, error.detail]],
                                  summary={"stage": "structure"})
            return self.store.run(run_id)

        rate = frozen_rate
        run = self.store.run(run_id)
        if rate is None and profile.price_currency != "RUB":
            try:
                rate = CbrRateProvider(self.cbr_transport, run["run_date"]).rate(profile.price_currency)
            except FxError as error:
                blockers.append(("FX_RATE_MISSING", str(error)))

        site_items, site_ok = [], False
        reader = self.site_reader_factory(profile)
        if reader is None:
            blockers.append(("SITE_SOURCE_NOT_CONFIGURED", "чтение сайта не настроено (STERBRUST_READONLY_REST_URL)"))
        else:
            try:
                snapshot = reader.read()
                site_items, site_ok = snapshot.items, True
                self._write(run_id, "site_snapshot", "site_snapshot.json", snapshot_to_json(site_items))
            except SiteReadError as error:
                blockers.append(("SITE_UNAVAILABLE", error.code))
        try:
            supplier_items = self.store.supplier_items(profile.supplier_code)
        except Exception as error:  # noqa: BLE001 - reference data only
            supplier_items = []
            warnings.append(("SUPPLIER_PARSE_UNAVAILABLE", type(error).__name__))

        last_ready = self.store.last_with_status(row["id"], ("READY",))
        previous_missing = (last_ready or {}).get("missing_runs") or {}
        merged: MergeResult = merge(parsed.records, site_items, supplier_items, rate, profile, previous_missing)
        for item in merged.blockers:
            if item not in blockers:
                blockers.append(item)
        warnings.extend(merged.run_warnings)
        products = sum(counter["products"] for counter in parsed.sheets.values())
        if last_ready and (last_ready.get("summary") or {}).get("products"):
            old = int(last_ready["summary"]["products"])
            if old and abs(products - old) / old > float(profile.row_count_change_ratio):
                warnings.append(("ROW_COUNT_CHANGE", f"товарных строк было {old}, стало {products}"))
        status = "BLOCKED" if blockers else "READY"
        created_msk = now.astimezone(MOSCOW)
        summary_body = build_summary(profile=profile, parsed=parsed, merged=merged, rate=rate, run_id=run_id,
                                     run_status=STATUS_LABELS[status], created_at=created_msk,
                                     source_label=f"{source_name} · SHA-256 {sha[:12]}", blockers=blockers, warnings=warnings)
        stamp = created_msk.strftime("%Y-%m-%d")
        code = profile.supplier_code.upper()
        self._write(run_id, "summary", f"{code}_svodka_{stamp}_run{run_id}.xlsx", summary_body)
        kda_sha = None
        if status == "READY":
            prefix = "" if profile.kda_profiles_confirmed else "PROVERKA_"
            self._write(run_id, "kda", f"{prefix}{code}_ceny_KDA_{stamp}_run{run_id}.xlsx",
                        build_kda(merged, profiles_confirmed=profile.kda_profiles_confirmed))
            kda_sha = kda_content_digest(merged)
        self.store.add_rows(run_id, merged.rows)
        summary = {
            "products": products, "records": len(parsed.records), "row_errors": len(parsed.errors),
            "sheets": parsed.sheets, "skipped_sheets": parsed.skipped_sheets, "columns": parsed.columns,
            "statuses": {k: v for k, v in merged.counters.items()},
            "site_items": len(site_items), "supplier_items": len(supplier_items),
            "profile_digest": profile.digest(), "kda_profiles_confirmed": profile.kda_profiles_confirmed,
        }
        self.store.finish_run(run_id, status, fx=rate.as_dict() if rate else None, summary=summary,
                              blockers=[list(b) for b in blockers], warnings=[list(w) for w in warnings],
                              missing_runs=merged.missing_runs if site_ok else previous_missing, kda_content_sha256=kda_sha)
        self.store.audit(_uid(user_id), "PRICE_RUN_FINISHED", run_id,
                         {"status": status, "version_id": version_id, "source_sha256": sha,
                          "kda_products": merged.counters.get("kda_products", 0), "kda_offers": merged.counters.get("kda_offers", 0)})
        return self.store.run(run_id)

    # ------------------------------------------------------------ reading
    def file(self, run_id: int, kind: str) -> tuple[str, bytes]:
        files = self.store.run_files(run_id)
        if kind not in {"summary", "kda", "source", "report"} or kind not in files:
            raise PriceListError("Файл не найден")
        run = self.store.run(run_id)
        if kind == "kda" and run["status"] != "READY":
            raise PriceListError("Файл для KDA выдаётся только для готового запуска")
        item = files[kind]
        return item["filename"], self.storage.read(item["storage_name"], item["sha256"])

    def overview(self, code: str) -> dict:
        row = self.profile_row(code)
        if (row["config"] or {}).get("kind") == "generic":
            return self.generic_overview(code)
        profile = PriceProfile.from_dict(row["config"])
        runs = self.store.runs(row["id"], 30)
        last_ready = self.store.last_with_status(row["id"], ("READY",))
        age_hours = None
        if last_ready and last_ready.get("finished_at"):
            age_hours = (self.now() - last_ready["finished_at"]).total_seconds() / 3600
        stale = age_hours is not None and age_hours > profile.max_success_age_hours
        sheet_url = None
        if row["source_kind"] == "google_sheets":
            try:
                sheet_url = google_sheet_url(row["source_ref"])
            except FetchError:
                sheet_url = None
        return {"row": row, "profile": profile, "runs": runs, "last_ready": last_ready, "age_hours": age_hours,
                "stale": stale, "latest": runs[0] if runs else None, "sheet_url": sheet_url}


def run_label(status: str) -> str:
    return STATUS_LABELS.get(status, status)


def decimal_text(value) -> str:
    if value is None:
        return "—"
    return f"{Decimal(str(value)):,.0f}".replace(",", " ")
