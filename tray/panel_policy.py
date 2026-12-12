"""Direct settings destinations in the main panel's page stack."""
from __future__ import annotations

from i18n import translate as _tr


SETTINGS = {
    "models": ("模型管理", "◇"),
    "scores": ("本地评分", "☆"),
    "strategy": ("路由策略", "⇄"),
    "system": ("系统设置", "⚙"),
}
# Links from earlier trays and panel actions, not additional sidebar entries.
SETTING_ALIASES = {"policy": "models", "accounts": "models", "boost": "models", "cli": "models",
                   "tuning": "strategy", "dna": "strategy"}


class PolicyPage:
    def build_setting(self, key, page):
        self.header(page, _tr(SETTINGS[key][0]))
        body = self.ttk.Frame(page)
        body.pack(fill="both", expand=True)
        getattr(self, f"build_setting_{key}")(body)

    def show_setting(self, key):
        if key in SETTINGS or key in SETTING_ALIASES:
            self.show(key)
