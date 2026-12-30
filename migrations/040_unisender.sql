-- «UniSender → Списки», read-only stage (ADR-041).
-- Additive: a new schema, no change to existing tables.  There is no table for writing to UniSender.
-- Open addresses, phones, IP, keys and provider answers are never stored: an address is an HMAC and a mask.
BEGIN;

CREATE SCHEMA unisender;

-- Which lists belong to which environment.  The runtime role only reads it: a profile changes by migration or by the DBA.
CREATE TABLE unisender.profiles (
    code            text PRIMARY KEY CHECK (code ~ '^[a-z][a-z0-9_]{1,31}$'),
    path            text NOT NULL DEFAULT 'N' CHECK (path IN ('N', 'S', 'W')),
    allowed_writers text[] NOT NULL DEFAULT '{}'
);
CREATE TABLE unisender.profile_lists (
    profile     text NOT NULL REFERENCES unisender.profiles(code),
    list_id     bigint NOT NULL CHECK (list_id > 0),
    role        text NOT NULL CHECK (role IN ('source', 'personal', 'business')),
    title       text NOT NULL CHECK (title <> ''),
    title_match text NOT NULL DEFAULT 'exact' CHECK (title_match IN ('exact', 'prefix')),
    PRIMARY KEY (profile, list_id),
    UNIQUE (profile, role)
);
INSERT INTO unisender.profiles (code) VALUES ('prod');
INSERT INTO unisender.profile_lists (profile, list_id, role, title, title_match) VALUES
    ('prod', 2, 'source', 'основная база', 'prefix'),
    ('prod', 911, 'personal', 'физические лица', 'exact'),
    ('prod', 912, 'business', 'юридические лица', 'exact');

-- Connection and settings of one profile.  Replacing the API key touches the key columns only.
CREATE TABLE unisender.accounts (
    profile             text PRIMARY KEY REFERENCES unisender.profiles(code),
    revision            bigint NOT NULL DEFAULT 0,
    enabled             boolean NOT NULL DEFAULT false,
    encrypted_key       bytea,
    key_version         text,
    checked_at          timestamptz,
    check_ok            boolean,
    schedule_enabled    boolean NOT NULL DEFAULT false,
    schedule_enabled_at timestamptz,
    schedule_time       time NOT NULL DEFAULT '09:00',
    -- Admission rule of question В4: 'a' active and available, 'b' also a confirmation time.
    consent_rule        text NOT NULL DEFAULT 'b' CHECK (consent_rule IN ('a', 'b')),
    -- Rule 17 waits for experiment К5.
    role_rule           boolean NOT NULL DEFAULT false,
    reference_rows      integer CHECK (reference_rows > 0),
    baseline_run_id     bigint,
    worker_seen_at      timestamptz,
    CHECK ((encrypted_key IS NULL) = (key_version IS NULL)),
    CHECK (NOT enabled OR encrypted_key IS NOT NULL)
);
INSERT INTO unisender.accounts (profile) VALUES ('prod');

-- Proof that the HMAC key file still holds the key of a version, not another key under the same number.
CREATE TABLE unisender.hmac_versions (
    version     text PRIMARY KEY,
    check_value text NOT NULL
);

-- Append-only: the newest row of a kind is in force.
CREATE TABLE unisender.dictionaries (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind       text NOT NULL CHECK (kind IN ('public_domains', 'role_names', 'own_domains')),
    entries    text[] NOT NULL CHECK (array_position(entries, NULL) IS NULL),
    reason     text NOT NULL,
    changed_by bigint,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
INSERT INTO unisender.dictionaries (kind, entries, reason) VALUES
    ('public_domains', string_to_array('mail.ru bk.ru inbox.ru list.ru internet.ru yandex.ru yandex.com ya.ru yandex.by yandex.kz yandex.com.tr gmail.com googlemail.com rambler.ru ro.ru autorambler.ru myrambler.ru rambler.ua lenta.ru outlook.com outlook.ru hotmail.com hotmail.ru live.com live.ru msn.com yahoo.com yahoo.ru yahoo.co.uk yahoo.de yahoo.fr yahoo.co.jp ymail.com rocketmail.com icloud.com icloud.ru me.com mac.com aol.com aim.com proton.me protonmail.com protonmail.ch pm.me gmx.com gmx.net gmx.de mail.com tutanota.com tuta.com', ' '), 'Начальный список из PR №1'),
    ('role_names', string_to_array('abuse admin billing contact help hostmaster info mail marketing noreply no-reply office postmaster root sales security support webmaster', ' '), 'Начальный список, проверить опытом К5'),
    ('own_domains', '{}', 'Пусто до ответа владельца');

CREATE TABLE unisender.runs (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile       text NOT NULL REFERENCES unisender.profiles(code),
    trigger       text NOT NULL CHECK (trigger IN ('manual', 'schedule')),
    slot          date,
    requested_by  bigint,
    revision      bigint NOT NULL,
    state         text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued', 'running', 'complete', 'stopped')),
    attempts      smallint NOT NULL DEFAULT 0,
    baseline      boolean NOT NULL DEFAULT false,
    requested_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at   timestamptz,
    snapshot_at   timestamptz,
    upper_bound   timestamptz,
    rules_version text,
    report        jsonb,
    reason        text,
    CHECK ((trigger = 'schedule') = (slot IS NOT NULL)),
    CHECK ((state IN ('complete', 'stopped')) = (finished_at IS NOT NULL)),
    UNIQUE (profile, slot)
);
CREATE UNIQUE INDEX unisender_one_open_run ON unisender.runs (profile) WHERE state IN ('queued', 'running');
ALTER TABLE unisender.accounts ADD FOREIGN KEY (baseline_run_id) REFERENCES unisender.runs(id);

-- Registry of refusals of the whole base.  A row is never deleted; it only stops being active.
CREATE TABLE unisender.refusals (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile       text NOT NULL REFERENCES unisender.profiles(code),
    contact_id    bigint NOT NULL,
    fingerprint   text,
    hmac_version  text REFERENCES unisender.hmac_versions(version),
    reason        text NOT NULL CHECK (reason IN ('UNSUBSCRIBED_ALL', 'SPAM_FOLDER', 'BLOCKED', 'UNSUBSCRIBED_LIST', 'DISABLED', 'REMOVED')),
    list_id       bigint,
    source        text NOT NULL CHECK (source IN ('snapshot', 'membership')),
    first_seen    timestamptz NOT NULL,
    last_seen     timestamptz NOT NULL,
    state         text NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'cancelled')),
    cancelled_by  bigint,
    cancelled_at  timestamptz,
    cancel_reason text,
    CHECK ((fingerprint IS NULL) = (hmac_version IS NULL)),
    CHECK ((state = 'cancelled') = (cancelled_at IS NOT NULL AND cancel_reason IS NOT NULL)),
    -- An opt-out and a block are never cancelled by hand, whatever the panel sends.
    CHECK (state = 'active' OR reason IN ('SPAM_FOLDER', 'DISABLED', 'REMOVED'))
);
CREATE UNIQUE INDEX unisender_active_refusal ON unisender.refusals (profile, contact_id, reason, list_id, fingerprint) NULLS NOT DISTINCT WHERE state = 'active';
CREATE INDEX unisender_refusals_by_fingerprint ON unisender.refusals (profile, fingerprint);

-- Who was seen in a target list.  A row is never deleted.
CREATE TABLE unisender.memberships (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile      text NOT NULL,
    list_id      bigint NOT NULL,
    contact_id   bigint NOT NULL,
    fingerprint  text,
    hmac_version text REFERENCES unisender.hmac_versions(version),
    source       text NOT NULL CHECK (source IN ('baseline', 'external', 'allowed_writer', 'module')),
    -- present: in the list at the last pass; vanished: the contact is not in the account; pending: left the list, waits for
    -- the administrator; removed: left the list, a refusal exists; closed: left the list, explained or cancelled.
    state        text NOT NULL DEFAULT 'present' CHECK (state IN ('present', 'vanished', 'pending', 'removed', 'closed')),
    first_seen   timestamptz NOT NULL,
    last_seen    timestamptz NOT NULL,
    CHECK ((fingerprint IS NULL) = (hmac_version IS NULL)),
    FOREIGN KEY (profile, list_id) REFERENCES unisender.profile_lists(profile, list_id),
    UNIQUE NULLS NOT DISTINCT (profile, contact_id, list_id, fingerprint)
);

-- «Ждёт решения администратора».
CREATE TABLE unisender.decisions (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile           text NOT NULL REFERENCES unisender.profiles(code),
    kind              text NOT NULL CHECK (kind IN ('ROWS_DROP', 'MASS_REMOVAL', 'RESTORED')),
    run_id            bigint REFERENCES unisender.runs(id),
    details           jsonb NOT NULL DEFAULT '{}',
    opened_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    resolved_at       timestamptz,
    resolved_by       bigint,
    resolution        text,
    resolution_reason text,
    CHECK ((resolved_at IS NULL) = (resolution IS NULL) AND (resolved_at IS NULL) = (resolution_reason IS NULL))
);
CREATE UNIQUE INDEX unisender_one_open_decision ON unisender.decisions (profile, kind) WHERE resolved_at IS NULL;

-- Outcomes of the last complete pass only.  Older passes keep numbers in runs.report.
CREATE TABLE unisender.outcomes (
    profile      text NOT NULL REFERENCES unisender.profiles(code),
    contact_id   bigint NOT NULL,
    run_id       bigint NOT NULL REFERENCES unisender.runs(id),
    outcome      text NOT NULL,
    reason       text NOT NULL,
    membership   bigint[] NOT NULL,
    masked       text NOT NULL,
    domain       text NOT NULL,
    subscribed   timestamptz,
    is_new       boolean NOT NULL,
    PRIMARY KEY (profile, contact_id)
);
CREATE INDEX unisender_outcomes_by_code ON unisender.outcomes (profile, outcome, contact_id);

-- Append-only journal of administrator actions: who, what, when, why.
CREATE TABLE unisender.events (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    profile       text NOT NULL REFERENCES unisender.profiles(code),
    operator_id   bigint NOT NULL,
    operator_name text NOT NULL,
    action        text NOT NULL,
    reason        text NOT NULL CHECK (reason <> ''),
    details       jsonb NOT NULL DEFAULT '{}',
    happened_at   timestamptz NOT NULL DEFAULT clock_timestamp()
);

COMMENT ON SCHEMA unisender IS 'UniSender lists, read-only stage (ADR-041): refusals, membership of the target lists, outcomes of the last pass';

DO $runtime$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'rc_runtime') THEN
        GRANT USAGE ON SCHEMA unisender TO rc_runtime;
        GRANT SELECT ON unisender.profiles, unisender.profile_lists, unisender.dictionaries TO rc_runtime;
        GRANT SELECT, UPDATE ON unisender.accounts TO rc_runtime;
        GRANT SELECT, INSERT ON unisender.hmac_versions, unisender.events TO rc_runtime;
        GRANT SELECT, INSERT, UPDATE ON unisender.runs, unisender.refusals, unisender.memberships, unisender.decisions TO rc_runtime;
        GRANT SELECT, INSERT, DELETE ON unisender.outcomes TO rc_runtime;
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA unisender TO rc_runtime;
    END IF;
END
$runtime$;

COMMIT;
