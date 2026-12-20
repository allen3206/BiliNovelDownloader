"""Windows CI 離線探索：漏掉核心回歸或略過任何測試都不得放行。"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

REQUIRED_MODULES = {
    "test_cover", "test_packer_protocol", "test_packer_runner", "test_packer_validation",
    "test_publication", "test_jobs", "test_desktop", "test_epub_tools",
    "test_updater", "test_release", "test_dpi",
}
REQUIRED_CASES = {
    "test_three_core_protocol_matrix_byte_split",
    "test_unknown_completion_exit_zero_is_not_success",
    "test_s2tw_language_names_urls_and_bytes",
    "test_three_volumes_second_conversion_fails",
    "test_external_race_second_file_preserved_restart_twice",
    "test_fake_process_to_verified_pair",
    "test_double_click_history_and_stale_callbacks",
    "test_close_refuse_then_accept_waits_for_worker",
    "test_existing_pair_changes_after_skip_decision",
    "test_pending_pair_during_close_is_always_shown",
    "test_preview_with_no_volume_heading_still_checks_count",
    "test_real_handshake_only_on_disposable_port",
    "test_exact_cli_only_and_hash",
    "test_unknown_cli_changed_hash_requires_new_confirmation",
    "test_manual_kernel_dialog_cancel_and_remember",
    "test_scaled_controls_and_volume_rows",
    "test_cover_reflows_and_cancels_pending_redraw",
    "test_local_and_upstream_verification_colors_are_independent",
    "test_exact_whitelist_and_hash",
    "test_existing_later_pair_before_filling_gap",
    "test_marker_changed_during_recovery_is_preserved",
    "test_navigation_must_reach_real_content",
    "test_snapshot_change_at_launch_blocks_even_remembered_core",
    "test_core_version_mismatch_never_sends_url",
    "test_catalog_identity_conflict_blocks_auto_download",
    "test_reject_extra_bytes_outside_zip",
}


class CoverageResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.passed = set()

    def addSuccess(self, test):
        super().addSuccess(test)
        self.passed.add(test.id())


def main():
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"))
    count = suite.countTestCases()
    result = unittest.TextTestRunner(verbosity=2, resultclass=CoverageResult).run(suite)
    print(f"Python {sys.version.split()[0]}: 發現 {count}、執行 {result.testsRun}、"
          f"通過 {len(result.passed)}、略過 {len(result.skipped)}")
    missing = REQUIRED_MODULES - {test.split(".")[0] for test in result.passed}
    missing |= REQUIRED_CASES - {test.split(".")[-1] for test in result.passed}
    if missing:
        print("關鍵測試缺漏或未通過：" + ", ".join(sorted(missing)))
    return int(not result.wasSuccessful() or bool(missing) or count < 193 or len(result.passed) != count)


if __name__ == "__main__":
    sys.exit(main())
