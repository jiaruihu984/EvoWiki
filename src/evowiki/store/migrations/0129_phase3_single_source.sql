CREATE TABLE IF NOT EXISTS forget_tombstone (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    target_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_forget_tombstone_user_status
    ON forget_tombstone (user_id, status);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, namespace)
);

CREATE TABLE IF NOT EXISTS wiki_state_domain (
    user_id TEXT NOT NULL,
    domain TEXT NOT NULL,
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, domain)
);

-- Legacy writers continue to update their old tables. Mirror only changed namespaces.
CREATE OR REPLACE FUNCTION mirror_user_settings() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    parts jsonb;
BEGIN
    IF TG_TABLE_NAME = 'bot_settings' THEN
        parts := jsonb_build_object('bot', NEW.settings);
    ELSE
        parts := jsonb_build_object('models', NEW.models, 'usage',
            to_jsonb(NEW) - 'user_id' - 'updated_at' - 'models');
    END IF;
    INSERT INTO user_settings(user_id, namespace, payload)
        SELECT NEW.user_id, key, value FROM jsonb_each(parts) ORDER BY key
        ON CONFLICT (user_id, namespace) DO UPDATE SET
            payload = excluded.payload, version = user_settings.version + 1, updated_at = now()
        WHERE user_settings.payload IS DISTINCT FROM excluded.payload;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER mirror_bot AFTER INSERT OR UPDATE ON bot_settings
    FOR EACH ROW EXECUTE FUNCTION mirror_user_settings();
CREATE OR REPLACE TRIGGER mirror_usage AFTER INSERT OR UPDATE ON usage_settings
    FOR EACH ROW EXECUTE FUNCTION mirror_user_settings();

INSERT INTO user_settings(user_id, namespace, payload)
    SELECT user_id, 'bot', settings FROM bot_settings
    UNION ALL SELECT user_id, 'models', models FROM usage_settings
    UNION ALL SELECT user_id, 'usage', to_jsonb(u) - 'user_id' - 'updated_at' - 'models'
        FROM usage_settings u
    ON CONFLICT DO NOTHING;

INSERT INTO user_settings(user_id, namespace, payload)
    SELECT DISTINCT ON (user_id, type) user_id,
        CASE type WHEN 'language_set' THEN 'language' WHEN 'review_settings_set' THEN 'review'
             ELSE 'refine' END,
        CASE WHEN type = 'language_set' THEN payload - 'type' ELSE payload->'settings' END
    FROM wiki_event WHERE type IN ('language_set','review_settings_set','refine_settings_set')
    ORDER BY user_id, type, seq DESC
    ON CONFLICT DO NOTHING;

-- Includes account creation, which appends language_set outside PgRepo.
CREATE OR REPLACE FUNCTION project_wiki_setting() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO user_settings(user_id, namespace, payload) VALUES (
        NEW.user_id,
        CASE NEW.type WHEN 'language_set' THEN 'language' WHEN 'review_settings_set' THEN 'review'
             ELSE 'refine' END,
        CASE WHEN NEW.type = 'language_set' THEN NEW.payload - 'type'
             ELSE NEW.payload->'settings' END)
    ON CONFLICT (user_id, namespace) DO UPDATE SET
        payload = excluded.payload, version = user_settings.version + 1, updated_at = now();
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER project_wiki_setting AFTER INSERT ON wiki_event
    FOR EACH ROW WHEN (NEW.type IN ('language_set','review_settings_set','refine_settings_set'))
    EXECUTE FUNCTION project_wiki_setting();
