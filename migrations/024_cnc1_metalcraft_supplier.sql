-- Register a passive supplier for MetalCraft machine tools. Activation is manual.
INSERT INTO suppliers (code, name, base_url, adapter_name, enabled, transport_mode, crawl_settings, rate_settings)
VALUES (
    'cnc1_metalcraft', 'CNC1 — станки MetalCraft', 'https://cnc1.ru/', 'cnc1_metalcraft', false, 'direct',
    '{"safety_gate_size": 3, "max_discovery_pages": 100, "max_run_duration_seconds": 3600}'::jsonb,
    '{"max_concurrency": 1, "min_request_interval_seconds": 2, "jitter_min_seconds": 0,
      "jitter_max_seconds": 1, "request_timeout_seconds": 20, "max_attempts": 1,
      "max_run_duration_seconds": 3600}'::jsonb
)
ON CONFLICT (code) DO NOTHING;
