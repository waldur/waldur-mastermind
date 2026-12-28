def config_keys(config, key):
    # ruleid: no-config-key-reads
    if config.SITE_NAME:
        # ruleid: no-config-key-reads
        config.TELEMETRY_DEPLOYMENT_ID = "abc"
    # ok: no-config-key-reads
    if config.is_enabled:
        return None
    # ok: no-config-key-reads
    return getattr(config, key)
