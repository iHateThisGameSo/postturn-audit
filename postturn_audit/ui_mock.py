"""GTK4 separate window for inspecting local post-turn audit reports."""

from __future__ import annotations

import sys
import threading
from typing import Any

from .capture import format_copy_for_chat
from .judge import JudgeConfig, JudgeError, explain_finding
from .store import AuditStore

try:
    import gi

    gi.require_version("Gtk", "4.0")
    from gi.repository import Gdk, GLib, Gtk
except Exception as error:  # pragma: no cover - depends on desktop
    raise RuntimeError("GTK4 is required to open the report window") from error


VERDICT_COLORS = {
    "pass": "#2ec27e",
    "warn": "#e5a50a",
    "fail": "#e01b24",
    "abstain": "#9a9996",
}


class AuditWindow(Gtk.ApplicationWindow):
    def __init__(self, app: Gtk.Application, store: AuditStore) -> None:
        super().__init__(application=app, title="Post-turn Audit")
        self.store = store
        self.current_turn: dict[str, Any] | None = None
        self.current_audit: dict[str, Any] | None = None
        self.set_default_size(1060, 740)

        header = Gtk.HeaderBar()
        header.set_show_title_buttons(True)
        refresh_btn = Gtk.Button(label="Refresh")
        refresh_btn.connect("clicked", lambda *_: self.reload())
        header.pack_start(refresh_btn)
        self.set_titlebar(header)

        paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        paned.set_position(310)
        self.set_child(paned)

        left_scroller = Gtk.ScrolledWindow()
        left_scroller.set_min_content_width(250)
        self.turn_list = Gtk.ListBox()
        self.turn_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.turn_list.connect("row-selected", self._on_row_selected)
        left_scroller.set_child(self.turn_list)
        paned.set_start_child(left_scroller)

        self.detail_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.detail_box.set_margin_top(20)
        self.detail_box.set_margin_bottom(20)
        self.detail_box.set_margin_start(24)
        self.detail_box.set_margin_end(24)
        paned.set_end_child(self.detail_box)

        self.status_label = Gtk.Label()
        self.status_label.set_xalign(0)
        self.detail_box.append(self.status_label)

        self.summary_label = Gtk.Label()
        self.summary_label.set_wrap(True)
        self.summary_label.set_xalign(0)
        self.detail_box.append(self.summary_label)

        self.meta_label = Gtk.Label()
        self.meta_label.add_css_class("dim-label")
        self.meta_label.set_xalign(0)
        self.meta_label.set_wrap(True)
        self.detail_box.append(self.meta_label)

        findings_scroller = Gtk.ScrolledWindow()
        findings_scroller.set_vexpand(True)
        findings_scroller.set_hexpand(True)
        self.findings_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        findings_scroller.set_child(self.findings_box)
        self.detail_box.append(findings_scroller)

        self.passed_expander = Gtk.Expander(label="Passed / verification details")
        self.passed_expander.set_expanded(False)
        self.checks_label = Gtk.Label()
        self.checks_label.set_xalign(0)
        self.checks_label.set_wrap(True)
        self.checks_label.set_margin_top(6)
        self.passed_expander.set_child(self.checks_label)
        self.detail_box.append(self.passed_expander)

        actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        actions.set_halign(Gtk.Align.END)

        self.copy_btn = Gtk.Button(label="Copy for chat")
        self.copy_btn.connect("clicked", self._on_copy_clicked)
        actions.append(self.copy_btn)

        self.review_btn = Gtk.Button(label="Mark reviewed")
        self.review_btn.connect("clicked", self._on_mark_reviewed)
        actions.append(self.review_btn)

        self.feedback_label = Gtk.Label()
        self.feedback_label.add_css_class("dim-label")
        self.feedback_label.set_xalign(0)
        self.detail_box.append(self.feedback_label)
        self.detail_box.append(actions)

        self.rows_data: list[tuple[dict[str, Any], dict[str, Any] | None]] = []
        self.reload()

    def reload(self) -> None:
        while True:
            child = self.turn_list.get_first_child()
            if child is None:
                break
            self.turn_list.remove(child)

        self.rows_data = []
        turns = self.store.list_turns(limit=50)
        for turn in turns:
            audit = self.store.get_audit_for_turn(turn["turn_id"])
            self.rows_data.append((turn, audit))
            row = Gtk.ListBoxRow()
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
            box.set_margin_top(8)
            box.set_margin_bottom(8)
            box.set_margin_start(10)
            box.set_margin_end(10)

            verdict = audit["verdict"] if audit else "pending"
            color = VERDICT_COLORS.get(verdict, "#77767b")
            rev_mark = "  [REV]" if self.store.is_turn_reviewed(turn["turn_id"]) else ""
            top = Gtk.Label()
            top.set_markup(
                f"<span weight='bold' foreground='{color}'>{GLib.markup_escape_text(verdict.upper())}</span>"
                f"<span size='small' foreground='#77767b'>{GLib.markup_escape_text(rev_mark)}  "
                f"{GLib.markup_escape_text(turn['captured_at'])}</span>"
            )
            top.set_xalign(0)
            box.append(top)

            prompt_preview = turn["snapshot"]["prompt"]["text"].replace("\n", " ")[:70]
            prompt_lbl = Gtk.Label(label=prompt_preview)
            prompt_lbl.set_xalign(0)
            prompt_lbl.set_wrap(True)
            box.append(prompt_lbl)
            row.set_child(box)
            self.turn_list.append(row)

        if self.rows_data:
            first = self.turn_list.get_row_at_index(0)
            if first is not None:
                self.turn_list.select_row(first)
        else:
            self._render_empty()

    def _clear_findings(self) -> None:
        while True:
            child = self.findings_box.get_first_child()
            if child is None:
                break
            self.findings_box.remove(child)

    def _render_empty(self) -> None:
        self.current_turn = None
        self.current_audit = None
        self.status_label.set_markup("<span size='x-large' weight='bold'>No audits</span>")
        self.summary_label.set_text("Run `postturn-audit console` or `postturn-audit seed-demo`.")
        self.meta_label.set_text(f"DB: {self.store.path}")
        self._clear_findings()
        self.checks_label.set_text("")
        self.passed_expander.set_visible(False)
        self.copy_btn.set_sensitive(False)
        self.review_btn.set_sensitive(False)

    def _on_row_selected(self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow | None) -> None:
        if row is None:
            return
        idx = row.get_index()
        if idx < 0 or idx >= len(self.rows_data):
            return
        turn, audit = self.rows_data[idx]
        self._render_turn(turn, audit)

    def _render_turn(self, turn: dict[str, Any], audit: dict[str, Any] | None) -> None:
        self._clear_findings()
        self.feedback_label.set_text("")
        self.current_turn = turn
        if audit is None:
            self.current_audit = None
            self.status_label.set_markup("<span size='x-large' weight='bold'>PENDING</span>")
            self.summary_label.set_text(turn["snapshot"]["prompt"]["text"])
            self.meta_label.set_text(f"Turn {turn['turn_id']} · {turn['app_name']} · no report yet")
            self.passed_expander.set_visible(False)
            self.copy_btn.set_sensitive(False)
            self.review_btn.set_sensitive(False)
            return

        report = audit["report"]
        self.current_audit = report
        verdict = report["verdict"]
        color = VERDICT_COLORS.get(verdict, "#77767b")
        self.status_label.set_markup(
            f"<span size='x-large' weight='bold' foreground='{color}'>{GLib.markup_escape_text(verdict.upper())}</span>"
        )
        self.summary_label.set_text(report["summary"])
        judge_name = (report.get("judge") or {}).get("name", "local")
        findings = report.get("findings") or []
        self.meta_label.set_text(
            f"Turn {report['turn_id']} · {turn['app_name']} · judge {judge_name} · "
            f"confidence {report['confidence']} · {len(findings)} finding(s)"
        )

        if not findings:
            clean = Gtk.Label(label="No failures or flags detected.")
            clean.set_xalign(0)
            self.findings_box.append(clean)
        else:
            for idx, item in enumerate(findings):
                self.findings_box.append(self._finding_card(turn, report, idx, item))

        checked = report.get("checked") or []
        unverified = report.get("unverified") or []
        reqs = turn["snapshot"].get("requirements") or []
        self.passed_expander.set_visible(True)
        self.passed_expander.set_expanded(False)
        self.passed_expander.set_label(
            f"Passed / verification details ({len(checked)} checked, {len(unverified)} unverified)"
        )
        details_parts = [
            "Checked: " + (", ".join(checked) or "none"),
            "Unverified: " + (", ".join(unverified) or "none"),
        ]
        if reqs:
            req_lines = [f"- [{'MUST' if r.get('must') else 'OPT'}] {r.get('text', '')}" for r in reqs]
            details_parts.append("Frozen requirements:\n" + "\n".join(req_lines))
        self.checks_label.set_text("\n".join(details_parts))
        self.copy_btn.set_sensitive(True)
        self.review_btn.set_sensitive(True)

    def _finding_card(
        self, turn: dict[str, Any], report: dict[str, Any], finding_index: int, item: dict[str, Any]
    ) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.add_css_class("card")
        box.set_margin_top(6)
        box.set_margin_bottom(6)

        sev = str(item.get("severity", "medium")).upper()
        title = str(item.get("title", item.get("code", "")))
        code = str(item.get("code", ""))
        explanation = str(item.get("explanation", ""))
        claim = (item.get("claim_span") or {}).get("text", "-")
        ev_list = item.get("evidence") or []
        evidence_text = "; ".join(f"[{e.get('doc')}] {e.get('text')}" for e in ev_list) if ev_list else "none"

        top_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        heading = Gtk.Label()
        heading.set_markup(
            f"<b>{GLib.markup_escape_text(sev)}</b>  {GLib.markup_escape_text(title)}  "
            f"<span foreground='#77767b'>{GLib.markup_escape_text(code)}</span>"
        )
        heading.set_xalign(0)
        heading.set_wrap(True)
        heading.set_hexpand(True)
        top_row.append(heading)

        explain_btn = Gtk.Button(label="Explain")
        top_row.append(explain_btn)
        box.append(top_row)

        detail = Gtk.Label(label=explanation)
        detail.set_wrap(True)
        detail.set_xalign(0)
        box.append(detail)

        evidence_label = Gtk.Label(label=f"Quote: {claim}\nEvidence: {evidence_text}")
        evidence_label.set_wrap(True)
        evidence_label.set_xalign(0)
        evidence_label.add_css_class("dim-label")
        box.append(evidence_label)

        expanded_label = Gtk.Label()
        expanded_label.set_wrap(True)
        expanded_label.set_xalign(0)
        cached = self.store.get_cached_explanation(str(report["audit_id"]), finding_index)
        if cached:
            expanded_label.set_text(cached)
            expanded_label.set_visible(True)
            explain_btn.set_label("Explained")
            explain_btn.set_sensitive(False)
        else:
            expanded_label.set_visible(False)
        box.append(expanded_label)

        def _on_explain(_btn: Gtk.Button) -> None:
            explain_btn.set_sensitive(False)
            explain_btn.set_label("Explaining...")
            expanded_label.set_text("Generating on-demand explanation...")
            expanded_label.set_visible(True)

            def _job() -> None:
                try:
                    text = explain_finding(turn["snapshot"], report, finding_index, JudgeConfig.from_env())
                    with AuditStore(self.store.path) as s:
                        s.append_event(
                            "finding_explanation",
                            str(report["turn_id"]),
                            {
                                "audit_id": str(report["audit_id"]),
                                "finding_index": finding_index,
                                "explanation": text,
                            },
                        )

                    def _done() -> bool:
                        expanded_label.set_text(text)
                        explain_btn.set_label("Explained")
                        return False

                    GLib.idle_add(_done)
                except (JudgeError, RuntimeError) as exc:
                    msg = f"Explain failed: {exc}"

                    def _fail() -> bool:
                        expanded_label.set_text(msg)
                        explain_btn.set_label("Explain")
                        explain_btn.set_sensitive(True)
                        return False

                    GLib.idle_add(_fail)

            threading.Thread(target=_job, daemon=True).start()

        explain_btn.connect("clicked", _on_explain)
        return box

    def _on_copy_clicked(self, *_args: object) -> None:
        if not self.current_audit:
            return
        display = Gdk.Display.get_default()
        if display is not None:
            clipboard = display.get_clipboard()
            clipboard.set(format_copy_for_chat(self.current_audit))
            self.feedback_label.set_text("Review text copied to clipboard.")

    def _on_mark_reviewed(self, *_args: object) -> None:
        if not self.current_audit:
            return
        self.store.append_event(
            "human_reviewed",
            str(self.current_audit["turn_id"]),
            {"audit_id": str(self.current_audit["audit_id"])},
        )
        self.feedback_label.set_text("Marked reviewed in local store.")
        self.reload()


class AuditApp(Gtk.Application):
    def __init__(self, db_path: str | None = None) -> None:
        super().__init__(application_id="local.postturn.audit")
        self.db_path = db_path
        self.store: AuditStore | None = None

    def do_activate(self) -> None:
        if self.store is None:
            self.store = AuditStore(self.db_path)
        window = AuditWindow(self, self.store)
        window.present()

    def do_shutdown(self) -> None:
        if self.store is not None:
            self.store.close()
            self.store = None
        Gtk.Application.do_shutdown(self)


def main(argv: list[str] | None = None) -> int:
    return AuditApp().run(argv or sys.argv[:1])


if __name__ == "__main__":
    raise SystemExit(main())
