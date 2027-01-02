import bot


def test_nav_stack_never_replays_actions():
    for data in ("settings:strong_routing", "settings:quick_replies",
                 "settings:backup_download", "freeze_ch:ch1",
                 "batch_interval:7", "batch_cycles:ch1",
                 "copy_when:ch1", "owner_bc_aud:all",
                 "media_preview:sched"):
        assert not bot._is_nav_screen(data), data
    for data in ("settings:sec:general", "settings:backup",
                 "channels", "pending"):
        assert bot._is_nav_screen(data), data
