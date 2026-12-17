"""Price wizard service: brands, generic profiles, recipes, links and runs (ТЗ V2).

Mixed into ``PriceListService``.  Never writes to the site (only ``*.list`` methods through the
catalog reader) and never executes anything from a recipe.  A failed run does not replace the last READY run.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit

from . import generic_match as GM
from . import recipe as R
from .catalog import PREVIEW_MAX_AGE, RUN_MAX_AGE
from .fetch import FetchError, choose_file, date_in_text
from .fx import CbrRateProvider, FxError, MOSCOW, moscow_today
from .generic import GenericProfile, jet_profiles, load_profile, maihong_profiles, profile_code_from_title
from .generic_output import build_import, build_report, file_name, import_digest
from .site_reader import SiteReadError
from .sources import read_source, stored_extension
from .store import TEST_TRIGGERS, BrandExists, ProfileBusy, ProfileExists
from .workbook import WorkbookError, extension_of

LOGGER = logging.getLogger(__name__)

GENERIC_TRIGGER_LABELS = {"yandex_fetch": "Получение с Яндекс Диска", "url_fetch": "Получение по ссылке", "test": "Проверка (пробный запуск)"}
MAX_NAME = 100


class PriceWizardError(RuntimeError):
    """Operator-facing problem: the text says what is wrong and what to do."""


def _uid(user_id):
    return user_id or None


def _digest(body) -> str:
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class GenericMixin:
    # ------------------------------------------------------------ brands
    def brand_normalized(self, name: str) -> str:
        from sterbrust_matching.normalization import normalize_brand
        aliases = {}
        try:
            aliases = self.store.approved_brand_aliases() if hasattr(self.store, "approved_brand_aliases") else {}
        except Exception:  # noqa: BLE001 - the alias table is reference data only
            aliases = {}
        return normalize_brand(name, aliases)

    def brand_check(self, name: str) -> dict:
        """Normalized form and the existing brand with the same normalized name (no duplicate is created)."""
        text = (name or "").strip()
        if not text or len(text) > MAX_NAME:
            raise PriceWizardError(f"Название бренда: от 1 до {MAX_NAME} символов")
        normalized = self.brand_normalized(text)
        if not normalized:
            raise PriceWizardError("В названии бренда нет букв или цифр")
        return {"name": text, "normalized": normalized, "existing": self.store.find_brand(normalized)}

    def create_brand(self, user_id, name: str) -> tuple[dict, bool]:
        """(brand row, created).  A name that normalizes to an existing brand returns that brand."""
        check = self.brand_check(name)
        if check["existing"]:
            return check["existing"], False
        try:
            brand_id = self.store.create_brand(check["name"], check["normalized"], _uid(user_id))
        except BrandExists:
            return self.store.find_brand(check["normalized"]), False
        self.store.audit(_uid(user_id), "PRICE_BRAND_CREATED", brand_id, {"name": check["name"], "normalized": check["normalized"]},
                         entity_type="price_brand")
        return self.store.brand(brand_id), True

    # ------------------------------------------------------------ profiles
    def _free_code(self, title: str) -> str:
        return profile_code_from_title(title, {p["code"] for p in self.store.profiles()})

    def create_profile(self, user_id, brand_id: int, title: str, *, source_kind: str = "manual", source_ref: str = "",
                       profile: GenericProfile | None = None) -> dict:
        brand = self.store.brand(brand_id)
        if not brand:
            raise PriceWizardError("Бренд не найден")
        title = (title or "").strip()
        if not title:
            title = brand["display_name"]
        if profile is None:
            profile = GenericProfile(code=self._free_code(title), title=title, brand_name=brand["display_name"])
        self._check_source(source_kind, source_ref)
        try:
            profile.validate()
            self.store.create_profile(profile, brand_id, source_kind, source_ref, _uid(user_id))
        except ProfileExists:
            raise PriceWizardError("Профиль с таким кодом уже есть") from None
        except ValueError as error:
            raise PriceWizardError(f"Профиль не создан: {error}") from None
        row = self.store.profile(profile.code)
        self.store.audit(_uid(user_id), "PRICE_PROFILE_CREATED", row["id"], {"code": profile.code, "brand_id": brand_id,
                                                                          "title": profile.title}, entity_type="price_profile")
        return row

    TEMPLATES = {"jet": ("JET", "yandex_disk", "https://disk.yandex.ru/d/icwQOJTzzqoeM", jet_profiles),
                 "maihong": ("Майхонг", "manual", "", maihong_profiles)}

    def create_from_templates(self, user_id, template: str = "jet") -> list[dict]:
        """Ready-made drafts.  JET: «JET · Дерево» and «JET · Металл» (the Metal recipe is saved as a DRAFT, not applied).
        Майхонг: «Майхонг · Прайс и остатки» (manual upload; codes are linked to site cards in SKU)."""
        if template not in self.TEMPLATES:
            raise PriceWizardError("Неизвестный шаблон")
        brand_name, source_kind, source_ref, factory = self.TEMPLATES[template]
        brand, _ = self.create_brand(user_id, brand_name)
        created = []
        for profile, recipe_body in factory():
            if self.store.profile(profile.code):
                created.append(self.store.profile(profile.code))
                continue
            row = self.create_profile(user_id, brand["id"], profile.title, source_kind=source_kind,
                                      source_ref=source_ref, profile=profile)
            if recipe_body is not None:
                self.save_recipe_draft(row["code"], user_id, json.dumps(recipe_body, ensure_ascii=False))
            created.append(row)
        return created

    def _check_source(self, kind: str, ref: str) -> None:
        from .fetch import FetchError as FE, validate_public_url, yandex_public_key
        if kind not in ("manual", "yandex_disk", "url"):
            raise PriceWizardError("Источник: загрузка файла, Яндекс Диск или ссылка")
        try:
            if kind == "yandex_disk":
                yandex_public_key(ref)
            elif kind == "url":
                validate_public_url(ref, resolver=self.resolver)
        except FE as error:
            raise PriceWizardError(str(error)) from None

    def update_generic(self, code: str, user_id, reason: str, **changes) -> int:
        row = self.profile_row(code)
        profile = load_profile(row["config"])
        if not isinstance(profile, GenericProfile):
            raise PriceWizardError("Это не профиль мастера")
        try:
            updated = profile.with_changes(**changes)
        except (ValueError, TypeError) as error:
            raise PriceWizardError(str(error)) from None
        version_id = self.store.save_version(row["id"], updated, _uid(user_id), reason)
        self.store.audit(_uid(user_id), "PRICE_PROFILE_VERSION_SAVED", row["id"],
                         {"profile": code, "version_id": version_id, "reason": reason, "changes": sorted(changes)},
                         entity_type="price_profile")
        return version_id

    def set_source(self, code: str, user_id, source_kind: str, source_ref: str) -> None:
        self._check_source(source_kind, source_ref.strip())
        self.profile_row(code)
        self.store.update_profile_source(code, source_kind, source_ref.strip())
        self.store.audit(_uid(user_id), "PRICE_PROFILE_SOURCE_SET", code, {"kind": source_kind}, entity_type="price_profile")

    def duplicate_profile(self, user_id, code: str, title: str) -> dict:
        """Copy settings into a new DRAFT profile.  Active rules, links and runs are not carried over;
        the recipe text is copied as a draft and stays switched off."""
        row = self.profile_row(code)
        profile = load_profile(row["config"])
        if not isinstance(profile, GenericProfile) or not row.get("brand_id"):
            raise PriceWizardError("Дублировать можно только профиль мастера")
        title = (title or "").strip() or f"{profile.title} (копия)"
        copy = GenericProfile.from_dict({**profile.as_dict(), "code": self._free_code(title), "title": title, "draft": True,
                                         "schedule_enabled": False, "kda_profiles_confirmed": False,
                                         "kda_product_profile_id": None, "kda_offer_profile_id": None, "file_label": ""})
        created = self.create_profile(user_id, row["brand_id"], title, source_kind=row["source_kind"], source_ref=row["source_ref"],
                                      profile=copy)
        source_recipe = self.store.active_recipe(row["id"]) or self.store.draft_recipe(row["id"])
        if source_recipe:
            self.save_recipe_draft(created["code"], user_id, json.dumps(source_recipe["body"], ensure_ascii=False))
        return created

    def _generic_row(self, code: str) -> dict:
        """Profile row of a wizard profile; the KAMI profile never goes through wizard actions (tests, rules, links)."""
        row = self.profile_row(code)
        if (row.get("config") or {}).get("kind") != "generic":
            raise PriceWizardError("Это не профиль мастера")
        return row

    # ------------------------------------------------------------ recipes
    def recipe_state(self, code: str) -> dict:
        row = self.profile_row(code)
        return {"active": self.store.active_recipe(row["id"]), "draft": self.store.draft_recipe(row["id"]),
                "history": self.store.recipes(row["id"])}

    def save_recipe_draft(self, code: str, user_id, text: str) -> dict:
        row = self._generic_row(code)
        try:
            body = R.spec_from_text(text)
        except R.RecipeError as error:
            raise PriceWizardError(f"Правила не сохранены: {error}") from None
        draft = self.store.save_recipe_draft(row["id"], body, _digest(body), _uid(user_id))
        self.store.audit(_uid(user_id), "PRICE_RECIPE_DRAFT_SAVED", draft["id"], {"profile": code, "version": draft["version"]},
                         entity_type="price_recipe")
        return draft

    def test_recipe(self, code: str, user_id, recipe_id: int | None = None) -> dict:
        """«Проверить на файле»: parse the profile's latest stored file with the draft.  No site read, no external action."""
        row = self._generic_row(code)
        draft = self.store.recipe(recipe_id) if recipe_id else self.store.draft_recipe(row["id"])
        if not draft or draft["profile_id"] != row["id"]:
            raise PriceWizardError("Сначала сохраните черновик правил")
        source_run = self._latest_source_run(row["id"])
        if source_run is None:
            raise PriceWizardError("Сначала загрузите файл: проверка идёт на файле профиля")
        body, name = self._source_of(source_run)
        start = self.store.start_run(row["id"], "test", _uid(user_id), moscow_today(self.now()), parent_run_id=source_run["id"], now=self.now())
        run = self._process(start, row, body, name, user_id, recipe_override=draft["body"], mode="recipe_test")
        if run["status"] == "READY":
            self.store.mark_recipe_tested(draft["id"], run["id"])
        return run

    def apply_recipe(self, code: str, user_id, recipe_id: int) -> dict:
        """Make a tested version the active one (``prices.manage``; audit event).  A version that was not
        tested successfully cannot be applied."""
        row = self._generic_row(code)
        recipe = self.store.recipe(recipe_id)
        if not recipe or recipe["profile_id"] != row["id"]:
            raise PriceWizardError("Версия правил не найдена")
        if recipe["state"] == "ACTIVE":
            raise PriceWizardError("Эта версия уже активна")
        if not recipe.get("activated_at"):  # never active before: a rollback needs no test, anything else does
            tested = self.store.run(recipe["tested_run_id"]) if recipe.get("tested_run_id") else None
            if not tested or tested["status"] != "READY":
                raise PriceWizardError("Версию нельзя применить: сначала нажмите «Проверить на файле» и добейтесь успешной проверки")
        try:
            R.validate_spec(recipe["body"])
        except R.RecipeError as error:
            raise PriceWizardError(f"Версия не проходит схему: {error}") from None
        previous = self.store.active_recipe(row["id"])
        active = self.store.activate_recipe(row["id"], recipe_id, _uid(user_id))
        self.store.audit(_uid(user_id), "PRICE_RECIPE_APPLIED", recipe_id,
                         {"profile": code, "version": active["version"], "previous_version": previous["version"] if previous else None,
                          "sha256": active["sha256"], "tested_run_id": recipe.get("tested_run_id")}, entity_type="price_recipe")
        return active

    def disable_recipe(self, code: str, user_id) -> None:
        row = self._generic_row(code)
        previous = self.store.active_recipe(row["id"])
        if not previous:
            raise PriceWizardError("Активных правил нет")
        self.store.deactivate_recipe(row["id"])
        self.store.audit(_uid(user_id), "PRICE_RECIPE_DISABLED", previous["id"], {"profile": code, "version": previous["version"]},
                         entity_type="price_recipe")

    def ai_task(self, code: str) -> str:
        """Text for «Скопировать задание для ИИ».  Nothing is sent anywhere: the operator reads it first.
        Prices, links, e-mails and long numbers are masked; the recipe schema is attached."""
        import re
        row = self.profile_row(code)
        latest = self._latest_source_run(row["id"])
        sample = ((latest or {}).get("summary") or {}).get("preview", []) if latest else []

        def mask(cell: str) -> str:
            text = str(cell)
            if re.fullmatch(r"[\d\s.,%-]+", text) and text.strip():
                return "<число>"
            if re.search(r"https?://|www\.|@", text):
                return "<скрыто>"
            return text[:60]
        lines = [f"{item['row']}: " + " | ".join(mask(c) for c in item["cells"]) for item in sample] or ["(образец появится после загрузки файла)"]
        schema = json.dumps(R.RECIPE_JSON_SCHEMA, ensure_ascii=False, indent=1)
        return (
            "Поставщик сдвигает шапку и вставляет колонку. Найди строку, где одновременно есть «Артикул», «Наименование» и «руб», "
            "независимо от номера строки и столбцов. Пропусти строки разделов и повторные заголовки. Сохрани артикул текстом, цены не "
            "пересчитывай. Если заголовки неоднозначны, верни предупреждение, не угадывай. Верни только JSON-рецепт по приложенной схеме.\n\n"
            f"Схема рецепта:\n{schema}\n\nОбразец (номер строки: ячейки; числа и ссылки скрыты):\n" + "\n".join(lines))

    # ------------------------------------------------------------ links (kept in SKU only)
    def save_link(self, code: str, user_id, key: str, target_kind: str, target_id: int) -> None:
        row = self._generic_row(code)
        profile = load_profile(row["config"])
        if not isinstance(profile, GenericProfile):
            raise PriceWizardError("Связи ведутся только у профилей мастера")
        key = R.normalize_key(key)
        if not key:
            raise PriceWizardError("Пустой код")
        snapshot = self.snapshots.latest(profile.property_ids())
        item = snapshot.by_id(target_kind, int(target_id)) if snapshot else None
        if item is None:
            raise PriceWizardError("Такой карточки нет в снимке сайта: проверьте ID и тип (товар или ТП)")
        if not item.active:
            raise PriceWizardError("Карточка на сайте неактивна: связь не сохранена")
        if profile.link_mode and not GM.Matcher(snapshot, profile).in_scope(item):
            raise PriceWizardError("Карточка относится к другому бренду: связь не сохранена")
        self.store.save_link(row["id"], key, target_kind, int(target_id), _uid(user_id))
        self.store.audit(_uid(user_id), "PRICE_LINK_SAVED", row["id"], {"profile": code, "code": key, "target": f"{target_kind}:{target_id}"},
                         entity_type="price_profile")

    MAX_BATCH_LINKS = 1000

    def remove_link(self, code: str, user_id, key: str) -> None:
        """Switch a saved link off (the row stays in the table as history).  The next run treats the code as unlinked again."""
        row = self._generic_row(code)
        key = R.normalize_key(key)
        link = self.store.links(row["id"]).get(key)
        if link is None:
            raise PriceWizardError("Такой связи нет: возможно, её уже сняли")
        self.store.deactivate_link(row["id"], key)
        self.store.audit(_uid(user_id), "PRICE_LINK_REMOVED", row["id"],
                         {"profile": code, "code": key, "target": f"{link['target_kind']}:{link['target_id']}"}, entity_type="price_profile")

    def saved_links(self, row: dict, snapshot) -> list[dict]:
        """Active links of the profile with the card name from the newest snapshot (empty name = the card is gone from it)."""
        out = []
        for key, link in sorted(self.store.links(row["id"]).items()):
            item = snapshot.by_id(link["target_kind"], int(link["target_id"])) if snapshot else None
            out.append({"key": key, "kind": link["target_kind"], "id": int(link["target_id"]), "name": item.name if item else "",
                        "active": bool(item and item.active), "known": item is not None, "confirmed_at": link.get("confirmed_at")})
        return out

    def link_requests(self, code: str, run_id: int | None = None) -> dict:
        """Rows of a run that wait for a link, with the hint by model (step 5 «Нужна связь»).  The run is the
        latest finished run of the profile unless ``run_id`` names one."""
        row = self._generic_row(code)
        run = self.store.run(run_id) if run_id else next((r for r in self.store.runs(row["id"], 50)
                                                          if r["status"] in ("READY", "BLOCKED") and (r.get("summary") or {}).get("stage") in ("full", "test")), None)
        snapshot = self.snapshots.latest(load_profile(row["config"]).property_ids())
        if run is None or run["profile_id"] != row["id"]:
            return {"run": None, "rows": [], "links": self.store.links(row["id"]), "saved": self.saved_links(row, snapshot)}
        wanted = []
        linked = self.store.links(row["id"])
        # A run that was made before a link was saved still lists the code: it is not waiting any more.
        asking = [rec for rec in self.store.generic_rows(run["id"], limit=100000)
                  if rec["status"] == GM.REVIEW and "LINK_REQUIRED" in (rec.get("reasons") or []) and rec["row_key"] not in linked]
        shared = self._shared_cards(row["id"], asking)
        for rec in asking:
            cards = []
            for ref in (rec.get("values") or {}).get("_candidates", []):
                kind, _, number = ref.partition(":")
                item = snapshot.by_id(kind, int(number)) if snapshot and number.isdigit() else None
                if item is not None:
                    cards.append({"kind": kind, "id": item.id, "name": item.name, "active": item.active})
            wanted.append({"key": rec["row_key"], "sheet": rec["sheet"], "row": rec["source_row"], "name": (rec.get("source_values") or {}).get("name", ""),
                           "price": (rec.get("source_values") or {}).get("price", ""), "currency": (rec.get("source_values") or {}).get("currency", ""),
                           "cards": cards, "hint": (rec.get("values") or {}).get("_hint", ""),
                           "shared": any(f"{c['kind']}:{c['id']}" in shared for c in cards),
                           "single": len(cards) == 1 and cards[0]["active"] and f"{cards[0]['kind']}:{cards[0]['id']}" not in shared})
        return {"run": run, "rows": wanted, "links": self.store.links(row["id"]), "saved": self.saved_links(row, snapshot)}

    def _shared_cards(self, profile_id: int, asking: list[dict]) -> set[str]:
        """Cards that more than one code asks for (or that already have a link of another code): the variants of one machine
        share a card on the site, so such a hint is never confirmed in a batch."""
        counts: dict[str, int] = {}
        for rec in asking:
            cards = (rec.get("values") or {}).get("_candidates", [])
            if len(cards) == 1:
                counts[cards[0]] = counts.get(cards[0], 0) + 1
        for link in self.store.links(profile_id).values():
            ref = f"{link['target_kind']}:{link['target_id']}"
            counts[ref] = counts.get(ref, 0) + 1
        return {ref for ref, number in counts.items() if number > 1}

    def confirm_hints(self, code: str, user_id, run_id: int, keys: list[str]) -> dict:
        """Save links for the chosen codes from the hint of the run (one card by model).  The browser sends only codes:
        the card is taken from the stored run and checked against the newest site snapshot, so a form cannot name a target."""
        row = self._generic_row(code)
        profile = load_profile(row["config"])
        if not isinstance(profile, GenericProfile) or not profile.link_mode:
            raise PriceWizardError("Подтверждение подсказок есть только у профилей со связями")
        run = self.store.run(run_id)
        if run is None or run["profile_id"] != row["id"]:
            raise PriceWizardError("Запуск не найден")
        keys = list(dict.fromkeys(R.normalize_key(k) for k in keys if R.normalize_key(k)))
        if not keys:
            raise PriceWizardError("Не выбрано ни одной строки")
        if len(keys) > self.MAX_BATCH_LINKS:
            raise PriceWizardError(f"За один раз не больше {self.MAX_BATCH_LINKS} строк")
        snapshot = self.snapshots.latest(profile.property_ids())
        if snapshot is None:
            raise PriceWizardError("Снимок сайта недоступен: обновите его на шаге 4")
        matcher = GM.Matcher(snapshot, profile)
        linked = self.store.links(row["id"])
        asking = {rec["row_key"]: rec for rec in self.store.generic_rows(run_id, limit=100000)
                  if rec["status"] == GM.REVIEW and "LINK_REQUIRED" in (rec.get("reasons") or []) and rec["row_key"] not in linked}
        saved, skipped = [], []
        shared = self._shared_cards(row["id"], list(asking.values()))
        for key in keys:
            rec = asking.get(key)
            cards = (rec.get("values") or {}).get("_candidates", []) if rec else []
            if len(cards) != 1 or cards[0] in shared:
                skipped.append(key)
                continue
            kind, _, number = cards[0].partition(":")
            item = snapshot.by_id(kind, int(number)) if number.isdigit() else None
            if item is None or not item.active or not matcher.in_scope(item):
                skipped.append(key)
                continue
            self.store.save_link(row["id"], key, kind, item.id, _uid(user_id))
            saved.append(key)
        self.store.audit(_uid(user_id), "PRICE_LINKS_CONFIRMED", row["id"],
                         {"profile": code, "run_id": run_id, "saved": len(saved), "skipped": len(skipped), "codes": saved[:200]},
                         entity_type="price_profile")
        return {"saved": len(saved), "skipped": skipped}

    # ------------------------------------------------------------ catalog snapshot
    def catalog_snapshot(self, profile: GenericProfile | None, *, force: bool = False, max_age: timedelta = PREVIEW_MAX_AGE):
        ids = profile.property_ids() if profile else set()
        return self.snapshots.current(ids, max_age, force=force)

    def refresh_catalog(self, user_id, code: str | None = None):
        profile = None
        if code:
            profile = load_profile(self.profile_row(code)["config"])
        snap = self.snapshots.current(profile.property_ids() if isinstance(profile, GenericProfile) else set(), PREVIEW_MAX_AGE, force=True)
        if snap is None:
            raise PriceWizardError("Чтение сайта не настроено (адрес вебхука)")
        self.store.audit(_uid(user_id), "PRICE_CATALOG_SNAPSHOT_READ", snap.snapshot_id, {"items": len(snap.items)}, entity_type="price_snapshot")
        return snap

    # ------------------------------------------------------------ runs: fetching
    def _fetch_generic(self, row: dict, user_id, trigger: str) -> dict:
        profile = load_profile(row["config"])
        kind = row["source_kind"]
        run_trigger = trigger if trigger == "schedule" else ("yandex_fetch" if kind == "yandex_disk" else "url_fetch")
        start = self.store.start_run(row["id"], run_trigger, _uid(user_id), moscow_today(self.now()), now=self.now())
        context: dict = {}
        try:
            if kind == "yandex_disk":
                if self.yandex_list is None or self.yandex_fetch is None:
                    raise FetchError("YANDEX_NOT_CONFIGURED", "получение с Яндекс Диска не настроено")
                files = self.yandex_list(row["source_ref"])
                chosen, candidates = choose_file(files, tuple(profile.source.get("file_words", [])), tuple(profile.source.get("exclude_words", [])))
                context["cloud"] = {"folder_files": [f["name"] for f in files],
                                    "candidates": [{"name": c["name"], "price_date": c["price_date"].isoformat() if c["price_date"] else None}
                                                   for c in candidates], "chosen": chosen["name"] if chosen else None}
                if chosen is None:
                    raise FetchError("YANDEX_FILE_NOT_FOUND", "в папке нет файла со словами из настроек профиля: "
                                     + ", ".join(profile.source.get("file_words", [])) + ". Загрузите файл вручную.")
                body = self.yandex_fetch(row["source_ref"], None if chosen.get("is_root_file") else chosen["path"])
                name = chosen["name"]
            else:
                if self.url_fetch is None:
                    raise FetchError("URL_NOT_CONFIGURED", "получение по ссылке не настроено")
                body = self.url_fetch(row["source_ref"])
                name = (urlsplit(row["source_ref"]).path.rsplit("/", 1)[-1] or "file")[:120]
                if extension_of(name) not in ("xlsx", "xls", "csv", "xml", "yml"):
                    name = "file"  # the content decides the format; a script name like export.php says nothing
        except FetchError as error:
            self.store.finish_run(start.run_id, "FETCH_FAILED", error_code=error.code, error_detail=str(error)[:500],
                                  summary={"stage": "fetch", **context})
            return self.store.run(start.run_id)
        except Exception as error:  # noqa: BLE001 - recorded, the previous READY stays
            self.store.finish_run(start.run_id, "FETCH_FAILED", error_code="FETCH_ERROR", error_detail=type(error).__name__,
                                  summary={"stage": "fetch", **context})
            return self.store.run(start.run_id)
        return self._process(start, row, body, name, user_id, context=context)

    def fetch_brand(self, brand_id: int, user_id) -> list[dict]:
        """Get every cloud profile of a brand.  Each profile is independent: one failure does not stop the others."""
        results = []
        for row in self.store.profiles_of_brand(brand_id):
            if row["source_kind"] not in ("yandex_disk", "url"):
                continue
            try:
                results.append(self.fetch_and_process(row["code"], user_id))
            except ProfileBusy:
                results.append({"id": None, "status": "BUSY", "profile_code": row["code"]})
        return results

    def assign_files(self, user_id, brand_id: int, files: list[tuple[str, bytes]]) -> list[dict]:
        """One or two files at once: each goes to the brand's profile whose words fit its name."""
        rows = [r for r in self.store.profiles_of_brand(brand_id) if isinstance(load_profile(r["config"]), GenericProfile)]
        out = []
        for filename, body in files:
            fits = []
            for row in rows:
                profile = load_profile(row["config"])
                chosen, _ = choose_file([{"name": filename}], tuple(profile.source.get("file_words", [])), tuple(profile.source.get("exclude_words", [])))
                if chosen is not None:
                    fits.append(row)
            if len(fits) != 1:
                out.append({"filename": filename, "error": "Не удалось выбрать профиль по названию файла: загрузите его в нужный профиль вручную"
                            if not fits else "Файл подходит нескольким профилям: загрузите его в нужный вручную"})
                continue
            try:
                run = self.upload_and_process(fits[0]["code"], filename, body, user_id)
                out.append({"filename": filename, "code": fits[0]["code"], "run": run})
            except ProfileBusy:
                out.append({"filename": filename, "code": fits[0]["code"], "error": "Профиль занят"})
        return out

    # ------------------------------------------------------------ runs: previews
    def test_run(self, code: str, user_id) -> dict:
        """«Проверить на примерах»: the whole pipeline on the profile's latest file with a snapshot up to 60 minutes old."""
        row = self._generic_row(code)
        source_run = self._latest_source_run(row["id"])
        if source_run is None:
            raise PriceWizardError("Сначала загрузите файл или получите его из облака")
        body, name = self._source_of(source_run)
        start = self.store.start_run(row["id"], "test", _uid(user_id), moscow_today(self.now()), parent_run_id=source_run["id"], now=self.now())
        return self._process(start, row, body, name, user_id, mode="full", snapshot_age=PREVIEW_MAX_AGE)

    def _latest_source_run(self, profile_id: int) -> dict | None:
        for run in self.store.runs(profile_id, 50):
            if run.get("source_sha256") and "source" in self.store.run_files(run["id"]):
                return run
        return None

    def _source_of(self, run: dict) -> tuple[bytes, str]:
        item = self.store.run_files(run["id"])["source"]
        return self.storage.read(item["storage_name"], item["sha256"]), run.get("source_name") or item["filename"]

    # ------------------------------------------------------------ runs: processing
    def _blocked(self, run_id: int, blockers, summary: dict, warnings=()) -> dict:
        self.store.finish_run(run_id, "BLOCKED", blockers=[list(b) for b in blockers], warnings=[list(w) for w in warnings], summary=summary)
        return self.store.run(run_id)

    def _process_generic(self, run_id: int, version_id, profile: GenericProfile, row: dict, body: bytes, source_name: str, user_id, *,
                         context: dict | None, recipe_override: dict | None, mode: str, snapshot_age: timedelta | None):
        now = self.now()
        sha = hashlib.sha256(body).hexdigest()
        self.store.set_source(run_id, source_name, sha)
        summary: dict = {"stage": mode, "profile_digest": profile.digest(), **(context or {})}
        try:
            ext = stored_extension(body, source_name)
            self._write(run_id, "source", source_name, body, ext=ext)
        except WorkbookError as error:
            self.store.finish_run(run_id, "FAILED", error_code=error.code, error_detail=str(error)[:500], summary=summary)
            return self.store.run(run_id)

        # --- rules: the active recipe, else the profile's own recognition
        active = self.store.active_recipe(row["id"]) if recipe_override is None else None
        recipe_body = recipe_override if recipe_override is not None else (active["body"] if active else None)
        recipe_label = (f"правила v{active['version']} ({active['sha256'][:8]})" if active else
                        ("проверяемый черновик правил" if recipe_override is not None else "распознавание по заголовкам профиля"))
        try:
            spec = profile.spec(recipe_body)
            read = read_source(body, source_name, profile.source, wanted_sheet=spec["sheet"].get("name"))
            extracted = R.extract(read.sheets, read.names, spec)
        except (WorkbookError, R.RecipeBlocked, R.RecipeError) as error:
            code = getattr(error, "code", "RECIPE_INVALID")
            detail = getattr(error, "detail", "") or str(error)
            if isinstance(error, WorkbookError):
                self.store.finish_run(run_id, "FAILED", error_code=error.code, error_detail=str(error)[:500], summary=summary)
                return self.store.run(run_id)
            return self._blocked(run_id, [(code, detail)], {**summary, "stage": "structure", "recipe": recipe_label})
        sheet_date = date_in_text(extracted.price_date_text)
        file_date = date_in_text(source_name)
        warnings: list[tuple[str, str]] = []
        if sheet_date and file_date and sheet_date != file_date:
            warnings.append(("PRICE_DATE_MISMATCH", f"в названии файла {file_date:%d.%m.%Y}, в листе {sheet_date:%d.%m.%Y}: взята дата листа"))
        price_date = sheet_date or file_date
        counts = {"rows": len(extracted.rows), "skipped": len(extracted.skipped) - len(extracted.blocks), "headers": len(extracted.blocks)}
        summary.update({
            **counts, "recipe": recipe_label, "recipe_version": active["version"] if active else None, "format": read.fmt,
            "sheets": extracted.used_sheets, "sheet_names": extracted.sheet_names, "price_date": price_date.isoformat() if price_date else None,
            "price_date_text": extracted.price_date_text, "info": read.info,
            "blocks": [{"sheet": b.sheet, "header_row": b.header_row, "columns": b.columns, "by_position": b.by_position, "rows": b.rows}
                       for b in extracted.blocks],
            "preview": R.preview_rows(read.sheets, 15),
        })
        if not extracted.rows:
            return self._blocked(run_id, [("NO_ROWS", "в файле нет строк товаров под найденной шапкой")], summary, warnings)
        last_ready = self.store.last_with_status(row["id"], ("READY",), exclude_triggers=TEST_TRIGGERS)
        if last_ready and (last_ready.get("summary") or {}).get("rows"):
            old = int(last_ready["summary"]["rows"])
            if old and abs(len(extracted.rows) - old) / old > float(profile.row_count_change_ratio):
                warnings.append(("ROW_COUNT_CHANGE", f"строк с кодом было {old}, стало {len(extracted.rows)}"))
        if mode == "recipe_test":
            self.store.finish_run(run_id, "READY", summary=summary, warnings=[list(w) for w in warnings])
            return self.store.run(run_id)
        if not profile.match_ready:
            return self._blocked(run_id, [("MATCH_NOT_CONFIGURED", "шаг 4: выберите поле сверки с Битриксом")],
                                 {**summary, "stage": "parsed"}, warnings)

        # --- site: a shared snapshot (age is shown), then prices of the matched cards only
        age_limit = snapshot_age or (RUN_MAX_AGE if mode == "full" else PREVIEW_MAX_AGE)
        try:
            snapshot = self.snapshots.current(profile.property_ids(), age_limit)
        except SiteReadError as error:
            return self._blocked(run_id, [("SITE_UNAVAILABLE", error.code)], summary, warnings)
        if snapshot is None:
            return self._blocked(run_id, [("SITE_SOURCE_NOT_CONFIGURED", "чтение сайта не настроено (STERBRUST_READONLY_REST_URL)")], summary, warnings)
        summary["snapshot"] = {"id": snapshot.snapshot_id, "taken_at": snapshot.taken_at.isoformat(), "items": len(snapshot.items),
                               "age_seconds": int(snapshot.age(now).total_seconds())}
        links = self.store.links(row["id"])
        matched, dropped, matcher = GM.identify(extracted.rows, snapshot, profile, links)
        blockers: list[tuple[str, str]] = []
        prices: dict = {}
        ids = GM.target_ids(matched)
        if ids:
            reader = self.catalog_reader_factory() if self.catalog_reader_factory else None
            if reader is None:
                return self._blocked(run_id, [("SITE_SOURCE_NOT_CONFIGURED", "чтение сайта не настроено")], summary, warnings)
            try:
                prices = reader.read_prices(ids, profile.price_group)
            except SiteReadError as error:
                return self._blocked(run_id, [("SITE_UNAVAILABLE", error.code)], summary, warnings)
        rates: dict = {}
        wanted = GM.currencies_needed(matched, profile) if profile.currency_field else ({profile.currency} - {"RUB"})
        if wanted:
            provider = CbrRateProvider(self.cbr_transport, self.store.run(run_id)["run_date"])
            for currency in sorted(wanted):  # one request per currency; a missing rate blocks the run
                try:
                    rates[currency] = provider.rate(currency)
                except FxError as error:
                    blockers.append(("FX_RATE_MISSING", str(error)))
        rate = next(iter(rates.values())) if len(rates) == 1 and not profile.currency_field else None
        blockers += GM.apply_prices(matched, prices, rates, profile)
        covered = {(m.target.kind, m.target.id) for m in matched if m.target}
        covered |= {(c.kind, c.id) for m in matched for c in m.candidates}
        sibling_note = ""
        siblings, notes = self._sibling_coverage(row, profile)
        covered |= siblings
        if notes:
            sibling_note = "; ".join(notes)
        not_in = GM.not_in_price(matcher, covered)
        result = GM.MatchResult(matched, not_in, blockers, warnings, GM.counters(matched, not_in), {})
        status = "BLOCKED" if blockers else "READY"
        run = self.store.run(run_id)
        created = now.astimezone(MOSCOW)
        confirmed = bool(profile.kda_profiles_confirmed) and not profile.draft
        report = build_report(profile=profile, extracted=extracted, result=result, dropped=dropped, rate=list(rates.values()), run_id=run_id,
                              run_status={"READY": "Готов", "BLOCKED": "Заблокирован"}[status], created_at=created,
                              source_label=f"{source_name} · SHA-256 {sha[:12]}", recipe_label=recipe_label,
                              snapshot_label=f"снимок №{snapshot.snapshot_id} от {snapshot.taken_at.astimezone(MOSCOW):%d.%m.%Y %H:%M} МСК, "
                                             f"возраст {int(snapshot.age(now).total_seconds() // 60)} мин",
                              blockers=blockers, warnings=warnings, confirmed=confirmed, sibling_note=sibling_note)
        day = created.date()
        self._write(run_id, "report", file_name(profile, run_id, day, kind="report", proverka=False), report)
        digest = None
        if status == "READY":
            self._write(run_id, "kda", file_name(profile, run_id, day, kind="kda", proverka=not confirmed),
                        build_import(matched, profile, confirmed=confirmed))
            digest = import_digest(matched)
        self.store.add_generic_rows(run_id, self._row_records(matched, not_in))
        summary.update({"statuses": result.counters, "records": len(matched), "dropped_duplicates": len(dropped),
                        "kda_profiles_confirmed": confirmed, "sibling_note": sibling_note})
        fx = (rate.as_dict() if rate else None) if not profile.currency_field else ({"rates": [r.as_dict() for r in rates.values()]} if rates else None)
        self.store.finish_run(run_id, status, fx=fx, summary=summary,
                              blockers=[list(b) for b in blockers], warnings=[list(w) for w in warnings], kda_content_sha256=digest)
        self.store.audit(_uid(user_id), "PRICE_RUN_FINISHED", run_id,
                         {"status": status, "version_id": version_id, "source_sha256": sha, "mode": mode, "trigger": run["trigger"],
                          "import_products": result.counters.get("import_products", 0), "import_offers": result.counters.get("import_offers", 0)})
        return self.store.run(run_id)

    def _sibling_coverage(self, row: dict, profile: GenericProfile) -> tuple[set, list[str]]:
        """Cards found by the last successful runs of the OTHER profiles of the brand with the same scope:
        they are not «Нет в прайсе» for this profile (V2 step 4)."""
        covered: set = set()
        notes: list[str] = []
        if not row.get("brand_id"):
            return covered, notes
        for other in self.store.profiles_of_brand(row["brand_id"]):
            if other["id"] == row["id"]:
                continue
            sibling = load_profile(other["config"])
            if not isinstance(sibling, GenericProfile) or sibling.scope != profile.scope:
                continue
            last = self.store.last_with_status(other["id"], ("READY",), exclude_triggers=TEST_TRIGGERS)
            if not last:
                notes.append(f"у профиля «{sibling.title}» нет успешного запуска, его позиции здесь не учтены")
                continue
            for item in self.store.generic_rows(last["id"], limit=100000):
                if item["status"] == GM.NOT_IN_PRICE:
                    continue  # «Нет в прайсе» of the sibling is not a position of its price list
                if item.get("target_id") and item.get("target_kind"):
                    covered.add((item["target_kind"], int(item["target_id"])))
                for candidate in (item.get("values") or {}).get("_candidates", []):
                    kind, _, number = candidate.partition(":")
                    if number.isdigit():
                        covered.add((kind, int(number)))
            notes.append(f"учтены позиции «{sibling.title}» (запуск №{last['id']})")
        return covered, notes

    @staticmethod
    def _row_records(matched: list[GM.MatchedRow], not_in) -> list[dict]:
        def text(value):
            if value is None:
                return None
            if isinstance(value, Decimal):
                return format(value.normalize(), "f")
            return str(value)
        records = []
        for m in matched:
            values = {k: (text(v.value) if hasattr(v, "state") else text(v) if isinstance(v, Decimal) else v) for k, v in m.row.values.items()}
            values.update({"_currency": m.currency, "_hint": m.hint_kind, "_article": m.row.article, "_price_state": getattr(m.row.values.get("price"), "state", None),
                           "_price_rub": text(m.price_rub), "_site_price": text(m.site_price), "_change": text(m.change_ratio),
                           "_candidates": [f"{c.kind}:{c.id}" for c in m.candidates], "_dups": m.duplicate_rows,
                           "_control": m.control_value, "_block": m.row.block, "_target_name": m.target.name if m.target else ""})
            records.append({"sheet": m.row.sheet, "source_row": m.row.row, "row_key": m.row.key, "status": m.status,
                            "target_kind": m.target.kind if m.target else None, "target_id": m.target.id if m.target else None,
                            "parent_id": m.target.parent_id if m.target else None, "values": values,
                            "source_values": dict(m.row.source), "reasons": list(dict.fromkeys(m.reasons)),
                            "warnings": list(dict.fromkeys(m.warnings))})
        for item in not_in:
            records.append({"sheet": "", "source_row": None, "row_key": "", "status": GM.NOT_IN_PRICE, "target_kind": item.kind,
                            "target_id": item.id, "parent_id": item.parent_id, "values": {"_target_name": item.name},
                            "source_values": {}, "reasons": [], "warnings": []})
        return records

    # ------------------------------------------------------------ reading for the UI
    def generic_overview(self, code: str) -> dict:
        row = self.profile_row(code)
        profile = load_profile(row["config"])
        runs = self.store.runs(row["id"], 30)
        last_ready = self.store.last_with_status(row["id"], ("READY",), exclude_triggers=TEST_TRIGGERS)
        latest = runs[0] if runs else None
        age_hours = None
        if last_ready and last_ready.get("finished_at"):
            age_hours = (self.now() - last_ready["finished_at"]).total_seconds() / 3600
        return {"row": row, "profile": profile, "runs": runs, "last_ready": last_ready, "latest": latest, "age_hours": age_hours,
                "stale": age_hours is not None and age_hours > profile.max_success_age_hours, "recipes": self.recipe_state(code),
                "links": self.store.links(row["id"]), "source_run": self._latest_source_run(row["id"])}

    def snapshot_info(self, profile: GenericProfile | None = None) -> dict:
        """Step 4: the newest snapshot (header and metadata only), its age and whether it has the profile's properties."""
        info = self.snapshots.latest_info()
        if info is None:
            return {"snapshot": None, "age_minutes": None, "covers": False}
        return {"snapshot": info, "age_minutes": int(info.age(self.now()).total_seconds() // 60),
                "covers": info.covers(profile.property_ids()) if profile else True}
