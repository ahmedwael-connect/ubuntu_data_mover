"""Main GTK 4 + Libadwaita window for Ubuntu Data Mover."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Optional

from gi.repository import Adw, Gio, GLib, Gtk  # type: ignore

from ubuntu_data_mover import __version__
from ubuntu_data_mover.core.drives import DriveWatcher, list_external_drives
from ubuntu_data_mover.core.engine import BackupEngine, RestoreEngine
from ubuntu_data_mover.core.models import (
    BackupManifest,
    BackupModuleId,
    BackupOptions,
    DriveInfo,
    MODULE_META,
    OperationResult,
    RestoreOptions,
    format_bytes,
)
from ubuntu_data_mover.core.modules import classify_home_entries, estimate_module_sizes


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application) -> None:
        super().__init__(application=app, title="Ubuntu Data Mover")
        self.set_default_size(880, 700)

        self._drives: list[DriveInfo] = []
        self._custom_paths: list[Path] = []
        self._custom_excludes: set[str] = set()
        self._selected_drive: Optional[DriveInfo] = None
        self._selected_backup: Optional[BackupManifest] = None
        self._last_seen_backup_ids: set[str] = set()
        self._cancel_event: Optional[threading.Event] = None
        self._is_running = False
        self._updating_drives = False
        self._op_start_time = 0.0
        self._last_progress_emit = 0.0
        self._last_result: Optional[OperationResult] = None

        self._backup_switches: dict[BackupModuleId, Adw.SwitchRow] = {}
        self._restore_switches: dict[str, Adw.SwitchRow] = {}

        self._build_ui()
        self._watcher = DriveWatcher(lambda: self._refresh_drives(auto_switch=True))
        self._watcher.start()
        self.connect("close-request", self._on_close)

        self._refresh_drives(auto_switch=True)
        self._start_size_estimation()

    def _on_close(self, *_args) -> bool:
        self._watcher.stop()
        if self._cancel_event is not None:
            self._cancel_event.set()
        return False

    def _build_ui(self) -> None:
        root_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.set_content(root_box)

        # Header Bar with ViewSwitcher
        header = Adw.HeaderBar()
        self._stack = Adw.ViewStack()
        switcher = Adw.ViewSwitcher()
        switcher.set_stack(self._stack)
        switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
        header.set_title_widget(switcher)

        refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Rescan connected drives")
        refresh_btn.connect("clicked", lambda *_: self._refresh_drives(auto_switch=True))
        header.pack_end(refresh_btn)

        about_btn = Gtk.Button(icon_name="help-about-symbolic", tooltip_text="About Ubuntu Data Mover")
        about_btn.connect("clicked", self._show_about)
        header.pack_start(about_btn)
        root_box.append(header)

        # Persistent Drive Bar
        drive_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        drive_bar.add_css_class("udm-drive-bar")
        drive_icon = Gtk.Image.new_from_icon_name("drive-harddisk-usb-symbolic")
        drive_bar.append(drive_icon)

        drive_label = Gtk.Label(label="Target Drive:")
        drive_label.add_css_class("heading")
        drive_bar.append(drive_label)

        self._drive_model = Gtk.StringList()
        self._drive_dropdown = Gtk.DropDown(model=self._drive_model)
        self._drive_dropdown.set_hexpand(True)
        self._drive_dropdown.connect("notify::selected", self._on_drive_selected)
        drive_bar.append(self._drive_dropdown)

        self._space_label = Gtk.Label(label="")
        self._space_label.add_css_class("dim-label")
        drive_bar.append(self._space_label)

        custom_btn = Gtk.Button(label="Choose Folder…", tooltip_text="Pick a custom backup folder or mount point")
        custom_btn.connect("clicked", self._on_pick_custom_folder)
        drive_bar.append(custom_btn)

        root_box.append(drive_bar)

        # Main Toast Overlay wrapping ViewStack
        self._toast_overlay = Adw.ToastOverlay()
        self._toast_overlay.set_vexpand(True)
        self._toast_overlay.set_child(self._stack)
        root_box.append(self._toast_overlay)

        # Pages
        self._backup_page = self._build_backup_page()
        self._restore_page = self._build_restore_page()
        self._progress_page = self._build_progress_page()

        self._stack.add_titled_with_icon(self._backup_page, "backup", "Backup", "drive-harddisk-symbolic")
        self._stack.add_titled_with_icon(self._restore_page, "restore", "Restore", "document-revert-symbolic")
        self._stack.add_titled_with_icon(self._progress_page, "progress", "Activity", "utilities-terminal-symbolic")

    def _build_backup_page(self) -> Gtk.Widget:
        page = Adw.PreferencesPage()

        # Detected backup banner group (shown when selected drive already has backups)
        self._backup_detected_group = Adw.PreferencesGroup()
        self._backup_detected_group.set_visible(False)
        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        card.add_css_class("udm-detected-card")
        icon = Gtk.Image.new_from_icon_name("emblem-ok-symbolic")
        icon.set_pixel_size(28)
        card.append(icon)

        text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        text_box.set_hexpand(True)
        self._detected_title_lbl = Gtk.Label(xalign=0, label="Backup detected on this drive")
        self._detected_title_lbl.add_css_class("title-4")
        self._detected_sub_lbl = Gtk.Label(xalign=0, label="")
        self._detected_sub_lbl.add_css_class("dim-label")
        text_box.append(self._detected_title_lbl)
        text_box.append(self._detected_sub_lbl)
        card.append(text_box)

        jump_restore_btn = Gtk.Button(label="Restore from This Backup")
        jump_restore_btn.add_css_class("suggested-action")
        jump_restore_btn.set_valign(Gtk.Align.CENTER)
        jump_restore_btn.connect("clicked", lambda *_: self._stack.set_visible_child_name("restore"))
        card.append(jump_restore_btn)

        self._backup_detected_group.add(card)
        page.add(self._backup_detected_group)

        # Modules group
        mod_group = Adw.PreferencesGroup(
            title="What to Back Up",
            description="Each category is saved as its own .tar.zst archive (safe on NTFS, exFAT, and ext4).",
        )
        for mod_id, meta in MODULE_META.items():
            row = Adw.SwitchRow(title=meta.title, subtitle=meta.description)
            row.set_active(meta.default_enabled)
            self._backup_switches[mod_id] = row
            mod_group.add(row)
        page.add(mod_group)

        # Exclusions & options group
        opt_group = Adw.PreferencesGroup(title="Space & Security Options")
        self._exclude_caches_row = Adw.SwitchRow(
            title="Exclude regenerable caches",
            subtitle="Skips ~/.cache, ~/.npm, Trash, and browser caches (keeps Downloads & AI models)",
        )
        self._exclude_caches_row.set_active(True)
        self._exclude_caches_row.connect("notify::active", lambda *_: self._start_size_estimation())
        opt_group.add(self._exclude_caches_row)

        self._exclude_dev_row = Adw.SwitchRow(
            title="Skip dev build folders",
            subtitle="Also excludes node_modules, .venv, venv, __pycache__, and target inside workspaces",
        )
        self._exclude_dev_row.set_active(False)
        opt_group.add(self._exclude_dev_row)

        self._custom_exclude_row = Adw.ActionRow(
            title="Custom folder exclusions",
            subtitle="All remaining home & dotfile folders included",
        )
        preview_btn = Gtk.Button(label="Preview & Exclude…")
        preview_btn.set_valign(Gtk.Align.CENTER)
        preview_btn.connect("clicked", self._on_open_exclude_dialog)
        self._custom_exclude_row.add_suffix(preview_btn)
        opt_group.add(self._custom_exclude_row)

        self._verify_after_row = Adw.SwitchRow(
            title="Verify backup integrity after writing",
            subtitle="Reads every archive back from the drive and verifies SHA-256 before finishing",
        )
        self._verify_after_row.set_active(True)
        opt_group.add(self._verify_after_row)

        self._copy_tool_row = Adw.SwitchRow(
            title="Copy Ubuntu Data Mover onto the drive",
            subtitle="Places the .deb installer and offline runnable tool in UbuntuDataMover_Tool/ for Ubuntu 26",
        )
        self._copy_tool_row.set_active(True)
        opt_group.add(self._copy_tool_row)

        self._encrypt_expander = Adw.ExpanderRow(
            title="Encrypt backup with passphrase (AES-256)",
            subtitle="Optional PBKDF2-protected encryption streamed directly to the drive",
            show_enable_switch=True,
        )
        self._encrypt_expander.set_enable_expansion(False)
        self._backup_pass_row = Adw.PasswordEntryRow(title="Passphrase")
        self._backup_pass_confirm_row = Adw.PasswordEntryRow(title="Confirm passphrase")
        self._encrypt_expander.add_row(self._backup_pass_row)
        self._encrypt_expander.add_row(self._backup_pass_confirm_row)
        opt_group.add(self._encrypt_expander)
        page.add(opt_group)

        # Action group
        action_group = Adw.PreferencesGroup()
        self._start_backup_btn = Gtk.Button(label="Start Backup to Drive")
        self._start_backup_btn.add_css_class("suggested-action")
        self._start_backup_btn.add_css_class("pill")
        self._start_backup_btn.set_halign(Gtk.Align.CENTER)
        self._start_backup_btn.set_margin_top(6)
        self._start_backup_btn.set_margin_bottom(18)
        self._start_backup_btn.connect("clicked", self._on_start_backup)
        action_group.add(self._start_backup_btn)
        page.add(action_group)

        return page

    def _build_restore_page(self) -> Gtk.Widget:
        wrapper = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self._restore_empty = Adw.StatusPage(
            icon_name="drive-harddisk-usb-symbolic",
            title="No Backup Detected",
            description="Connect the external drive containing your Ubuntu Data Mover backup, or click 'Choose Folder…' above.",
        )
        self._restore_empty.set_vexpand(True)
        wrapper.append(self._restore_empty)

        self._restore_prefs = Adw.PreferencesPage()
        self._restore_prefs.set_vexpand(True)
        self._restore_prefs.set_visible(False)

        # Backup selector group
        sel_group = Adw.PreferencesGroup(
            title="Detected Backups",
            description="Verified via ubuntu-data-mover-v1 manifest signature.",
        )
        self._backup_model = Gtk.StringList()
        self._backup_combo = Adw.ComboRow(title="Select Backup", model=self._backup_model)
        self._backup_combo.connect("notify::selected", self._on_backup_selected)
        sel_group.add(self._backup_combo)

        self._restore_meta_row = Adw.ActionRow(title="Source System", subtitle="—")
        sel_group.add(self._restore_meta_row)
        self._restore_prefs.add(sel_group)

        # Passphrase group (shown only when encrypted)
        self._restore_pass_group = Adw.PreferencesGroup(title="Encrypted Backup")
        self._restore_pass_group.set_visible(False)
        self._restore_pass_row = Adw.PasswordEntryRow(title="Enter backup passphrase")
        self._restore_pass_group.add(self._restore_pass_row)
        self._restore_prefs.add(self._restore_pass_group)

        # Modules present in backup
        self._restore_modules_group = Adw.PreferencesGroup(
            title="Modules to Restore",
            description="Only categories included in this backup are shown.",
        )
        self._restore_prefs.add(self._restore_modules_group)

        # Safety toggles
        safety_group = Adw.PreferencesGroup(title="Safety Protections")
        self._verify_checksums_row = Adw.SwitchRow(
            title="Verify SHA-256 checksums before restoring",
            subtitle="Detects corrupted or tampered archives before touching your files",
        )
        self._verify_checksums_row.set_active(True)
        safety_group.add(self._verify_checksums_row)

        self._rollback_row = Adw.SwitchRow(
            title="Snapshot overwritten files for rollback",
            subtitle="Copies existing target files to ~/.ubuntu-mover-pre-restore/<timestamp>/",
        )
        self._rollback_row.set_active(True)
        safety_group.add(self._rollback_row)
        self._restore_prefs.add(safety_group)

        # Action buttons
        r_action = Adw.PreferencesGroup()
        r_btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12, halign=Gtk.Align.CENTER)
        r_btn_box.set_margin_top(6)
        r_btn_box.set_margin_bottom(18)

        self._verify_backup_btn = Gtk.Button(label="Verify Backup Integrity")
        self._verify_backup_btn.add_css_class("pill")
        self._verify_backup_btn.connect("clicked", self._on_verify_backup)
        r_btn_box.append(self._verify_backup_btn)

        self._start_restore_btn = Gtk.Button(label="Start Safe Restore")
        self._start_restore_btn.add_css_class("suggested-action")
        self._start_restore_btn.add_css_class("pill")
        self._start_restore_btn.connect("clicked", self._on_start_restore)
        r_btn_box.append(self._start_restore_btn)

        r_action.add(r_btn_box)
        self._restore_prefs.add(r_action)

        wrapper.append(self._restore_prefs)
        return wrapper

    def _build_progress_page(self) -> Gtk.Widget:
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        box.set_margin_top(18)
        box.set_margin_bottom(18)
        box.set_margin_start(22)
        box.set_margin_end(22)

        self._progress_title = Gtk.Label(xalign=0, label="Ready")
        self._progress_title.add_css_class("title-2")
        box.append(self._progress_title)

        self._progress_sub = Gtk.Label(xalign=0, label="No active operation.")
        self._progress_sub.add_css_class("dim-label")
        box.append(self._progress_sub)

        self._progress_bar = Gtk.ProgressBar()
        self._progress_bar.set_show_text(True)
        box.append(self._progress_bar)

        scrolled = Gtk.ScrolledWindow()
        scrolled.set_vexpand(True)
        scrolled.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        self._log_view = Gtk.TextView()
        self._log_view.set_editable(False)
        self._log_view.set_cursor_visible(False)
        self._log_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self._log_view.add_css_class("udm-log-view")
        self._log_buf = self._log_view.get_buffer()
        scrolled.set_child(self._log_view)
        box.append(scrolled)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10, halign=Gtk.Align.END)
        self._open_report_btn = Gtk.Button(label="Open Report / Folder")
        self._open_report_btn.set_visible(False)
        self._open_report_btn.connect("clicked", self._on_open_result_folder)
        btn_row.append(self._open_report_btn)

        self._cancel_btn = Gtk.Button(label="Cancel")
        self._cancel_btn.add_css_class("destructive-action")
        self._cancel_btn.set_sensitive(False)
        self._cancel_btn.connect("clicked", self._on_cancel)
        btn_row.append(self._cancel_btn)
        box.append(btn_row)

        return box

    def _toast(self, message: str) -> None:
        self._toast_overlay.add_toast(Adw.Toast(title=message))

    def _append_log(self, line: str) -> None:
        end_iter = self._log_buf.get_end_iter()
        self._log_buf.insert(end_iter, line + "\n")
        mark = self._log_buf.create_mark(None, self._log_buf.get_end_iter(), False)
        self._log_view.scroll_to_mark(mark, 0.0, False, 0.0, 1.0)

    def _refresh_drives(self, auto_switch: bool = False) -> None:
        prev_mount = str(self._selected_drive.mountpoint) if self._selected_drive else None
        self._drives = list_external_drives(include_custom_paths=self._custom_paths)

        self._updating_drives = True
        try:
            self._drive_model.splice(0, self._drive_model.get_n_items(), [])
            if not self._drives:
                self._drive_model.append("No external drive detected — plug in your HDD or choose a folder")
                self._drive_dropdown.set_sensitive(False)
                self._selected_drive = None
                self._space_label.set_label("")
                self._start_backup_btn.set_sensitive(False)
                self._update_detected_backups_ui(auto_switch=False)
                return

            self._drive_dropdown.set_sensitive(True)
            selected_idx = 0
            for idx, d in enumerate(self._drives):
                suffix = f" — {len(d.detected_backups)} backup(s)" if d.detected_backups else ""
                self._drive_model.append(f"{d.display_name} [{d.mountpoint}]{suffix}")
                if prev_mount and str(d.mountpoint) == prev_mount:
                    selected_idx = idx
                elif not prev_mount and d.detected_backups:
                    selected_idx = idx

            self._drive_dropdown.set_selected(selected_idx)
            self._selected_drive = self._drives[selected_idx]
        finally:
            self._updating_drives = False
        self._update_drive_status(auto_switch=auto_switch)

    def _on_drive_selected(self, *_args) -> None:
        if self._updating_drives:
            return
        idx = self._drive_dropdown.get_selected()
        if 0 <= idx < len(self._drives):
            self._selected_drive = self._drives[idx]
            self._update_drive_status(auto_switch=False)

    def _update_drive_status(self, auto_switch: bool = False) -> None:
        d = self._selected_drive
        if d is None:
            self._space_label.set_label("")
            self._start_backup_btn.set_sensitive(False)
            return
        self._space_label.set_label(f"{format_bytes(d.free_bytes)} free / {format_bytes(d.total_bytes)}")
        self._start_backup_btn.set_sensitive(not self._is_running)
        self._update_detected_backups_ui(auto_switch=auto_switch)

    def _update_detected_backups_ui(self, auto_switch: bool = False) -> None:
        backups = self._selected_drive.detected_backups if self._selected_drive else []
        new_ids = {b.backup_id for b in backups}
        discovered_new = bool(new_ids - self._last_seen_backup_ids)
        self._last_seen_backup_ids = new_ids

        if not backups:
            self._backup_detected_group.set_visible(False)
            self._restore_empty.set_visible(True)
            self._restore_prefs.set_visible(False)
            self._selected_backup = None
            return

        latest = backups[0]
        enc_txt = " • Encrypted" if latest.encrypted else ""
        self._detected_title_lbl.set_label(f"Ubuntu Data Mover backup found ({latest.source_hostname})")
        self._detected_sub_lbl.set_label(
            f"{latest.source_os} • {latest.created_at} • {format_bytes(latest.total_size_bytes)}{enc_txt}"
        )
        self._backup_detected_group.set_visible(True)

        self._backup_model.splice(0, self._backup_model.get_n_items(), [])
        for b in backups:
            lock = "🔒 " if b.encrypted else ""
            self._backup_model.append(f"{lock}{b.backup_id} ({format_bytes(b.total_size_bytes)})")
        self._backup_combo.set_selected(0)
        self._restore_empty.set_visible(False)
        self._restore_prefs.set_visible(True)
        self._populate_restore_modules(latest)

        if auto_switch and discovered_new and not self._is_running:
            self._stack.set_visible_child_name("restore")
            self._toast("Detected Ubuntu Data Mover backup on connected drive!")

    def _on_backup_selected(self, *_args) -> None:
        if not self._selected_drive:
            return
        idx = self._backup_combo.get_selected()
        backups = self._selected_drive.detected_backups
        if 0 <= idx < len(backups):
            self._populate_restore_modules(backups[idx])

    def _populate_restore_modules(self, manifest: BackupManifest) -> None:
        self._selected_backup = manifest
        enc_badge = "Encrypted (AES-256)" if manifest.encrypted else "Not encrypted"
        self._restore_meta_row.set_title(f"{manifest.source_os} — {manifest.source_hostname} ({manifest.source_username})")
        self._restore_meta_row.set_subtitle(f"Created {manifest.created_at} • {format_bytes(manifest.total_size_bytes)} • {enc_badge}")
        self._restore_pass_group.set_visible(manifest.encrypted)

        for row in self._restore_switches.values():
            self._restore_modules_group.remove(row)
        self._restore_switches.clear()

        for mod in manifest.modules:
            meta = MODULE_META.get(BackupModuleId(mod.id)) if mod.id in BackupModuleId._value2member_map_ else None
            title = meta.title if meta else mod.id
            sub = f"{format_bytes(mod.size_bytes)}" + (f" • {mod.notes}" if mod.notes else "")
            row = Adw.SwitchRow(title=title, subtitle=sub)
            row.set_active(True)
            self._restore_switches[mod.id] = row
            self._restore_modules_group.add(row)

    def _on_pick_custom_folder(self, *_args) -> None:
        dialog = Gtk.FileDialog(title="Select Drive Mountpoint or Backup Folder")
        dialog.select_folder(self, None, self._on_custom_folder_chosen)

    def _on_custom_folder_chosen(self, dialog: Gtk.FileDialog, res: Gio.AsyncResult) -> None:
        try:
            gfile = dialog.select_folder_finish(res)
        except Exception:
            return
        path_str = gfile.get_path()
        if not path_str:
            return
        path = Path(path_str)
        if path not in self._custom_paths:
            self._custom_paths.append(path)
        self._refresh_drives(auto_switch=True)
        for idx, d in enumerate(self._drives):
            if d.mountpoint == path:
                self._drive_dropdown.set_selected(idx)
                break

    def _on_open_exclude_dialog(self, *_args) -> None:
        home_dir = Path.home()
        classified = classify_home_entries(
            home_dir,
            exclude_caches=self._exclude_caches_row.get_active(),
            custom_excludes=[],
        )

        dlg = Adw.Window(
            transient_for=self,
            modal=True,
            title="Preview & Exclude Folders",
            default_width=520,
            default_height=540,
        )
        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        dlg.set_content(root)

        hdr = Adw.HeaderBar()
        done_btn = Gtk.Button(label="Done")
        done_btn.add_css_class("suggested-action")
        done_btn.connect("clicked", lambda *_: dlg.close())
        hdr.pack_end(done_btn)
        root.append(hdr)

        page = Adw.PreferencesPage()
        page.set_vexpand(True)
        root.append(page)

        for mod_id, group_title in (
            (BackupModuleId.HOME_FILES, "Personal & Workspace Folders"),
            (BackupModuleId.DOTFILES_DEV, "Dotfiles & AI/IDE Configs"),
        ):
            grp = Adw.PreferencesGroup(title=group_title)
            names = classified.get(mod_id, [])
            if not names:
                grp.add(Adw.ActionRow(title="No items found"))
            for name in names:
                row = Adw.SwitchRow(title=name)
                row.set_active(name not in self._custom_excludes)

                def _on_toggle(sw: Adw.SwitchRow, _pspec, _name: str = name) -> None:
                    if sw.get_active():
                        self._custom_excludes.discard(_name)
                    else:
                        self._custom_excludes.add(_name)
                    self._update_custom_exclude_subtitle()

                row.connect("notify::active", _on_toggle)
                grp.add(row)
            page.add(grp)

        dlg.connect("close-request", lambda *_: (self._start_size_estimation(), False)[1])
        dlg.present()

    def _update_custom_exclude_subtitle(self) -> None:
        if not self._custom_excludes:
            self._custom_exclude_row.set_subtitle("All remaining home & dotfile folders included")
        else:
            names = sorted(self._custom_excludes)
            preview = ", ".join(names[:4]) + ("…" if len(names) > 4 else "")
            self._custom_exclude_row.set_subtitle(f"Excluding {len(names)} item(s): {preview}")

    def _start_size_estimation(self) -> None:
        exclude_caches = self._exclude_caches_row.get_active()
        custom = list(self._custom_excludes)

        def _worker() -> None:
            est = estimate_module_sizes(Path.home(), exclude_caches=exclude_caches, custom_excludes=custom)
            GLib.idle_add(self._apply_size_estimates, est)

        threading.Thread(target=_worker, daemon=True).start()

    def _apply_size_estimates(self, estimates: dict[BackupModuleId, int]) -> bool:
        for mod_id, size in estimates.items():
            row = self._backup_switches.get(mod_id)
            if row is None:
                continue
            meta = MODULE_META[mod_id]
            if size > 0:
                row.set_subtitle(f"{meta.description}  (~{format_bytes(size)})")
            else:
                row.set_subtitle(meta.description)
        return False

    def _on_start_backup(self, *_args) -> None:
        if self._is_running or self._selected_drive is None:
            return
        selected_mods = [m for m, sw in self._backup_switches.items() if sw.get_active()]
        if not selected_mods:
            self._toast("Select at least one module to back up.")
            return

        encrypt = self._encrypt_expander.get_enable_expansion()
        passphrase = self._backup_pass_row.get_text()
        confirm = self._backup_pass_confirm_row.get_text()
        if encrypt:
            if not passphrase:
                self._toast("Please enter an encryption passphrase.")
                return
            if passphrase != confirm:
                self._toast("Encryption passphrases do not match.")
                return

        options = BackupOptions(
            dest_mountpoint=self._selected_drive.mountpoint,
            modules=selected_mods,
            exclude_caches=self._exclude_caches_row.get_active(),
            exclude_dev_artifacts=self._exclude_dev_row.get_active(),
            custom_excludes=sorted(self._custom_excludes),
            encrypt=encrypt,
            passphrase=passphrase,
            copy_tool_bundle=self._copy_tool_row.get_active(),
            verify_after_backup=self._verify_after_row.get_active(),
        )
        self._begin_operation("Backing Up System Data…")
        engine = BackupEngine(cancel_event=self._cancel_event)

        def _worker() -> None:
            res = engine.run(
                options,
                progress_cb=self._throttled_progress_cb,
                log_cb=lambda msg: GLib.idle_add(self._append_log, msg),
            )
            GLib.idle_add(self._finish_operation, res)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_verify_backup(self, *_args) -> None:
        if self._is_running or self._selected_backup is None or self._selected_backup.backup_dir is None:
            return
        passphrase = self._restore_pass_row.get_text()
        if self._selected_backup.encrypted and not passphrase:
            self._toast("Enter the passphrase to verify this encrypted backup.")
            return

        bdir = self._selected_backup.backup_dir
        self._begin_operation("Verifying Backup Integrity…")
        engine = RestoreEngine(cancel_event=self._cancel_event)

        def _worker() -> None:
            res = engine.verify_backup(
                bdir,
                passphrase=passphrase,
                log_cb=lambda msg: GLib.idle_add(self._append_log, msg),
            )
            GLib.idle_add(self._finish_operation, res)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_start_restore(self, *_args) -> None:
        if self._is_running or self._selected_backup is None or self._selected_backup.backup_dir is None:
            return
        selected_mods = [
            BackupModuleId(mid)
            for mid, sw in self._restore_switches.items()
            if sw.get_active() and mid in BackupModuleId._value2member_map_
        ]
        if not selected_mods:
            self._toast("Select at least one module to restore.")
            return

        passphrase = self._restore_pass_row.get_text()
        if self._selected_backup.encrypted and not passphrase:
            self._toast("Enter the passphrase to decrypt this backup.")
            return

        options = RestoreOptions(
            backup_dir=self._selected_backup.backup_dir,
            modules=selected_mods,
            passphrase=passphrase,
            verify_checksums=self._verify_checksums_row.get_active(),
            create_rollback_snapshot=self._rollback_row.get_active(),
        )
        rollback_txt = "ON (saved in ~/.ubuntu-mover-pre-restore/)" if options.create_rollback_snapshot else "OFF"
        dialog = Adw.MessageDialog(
            transient_for=self,
            heading="Confirm Safe Restore",
            body=(
                f"Restore {len(selected_mods)} module(s) from '{self._selected_backup.backup_id}' "
                f"into {Path.home()}?\n\n"
                f"• SHA-256 verification: {'ON' if options.verify_checksums else 'OFF'}\n"
                f"• Pre-restore rollback snapshot: {rollback_txt}"
            ),
        )
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("restore", "Restore Now")
        dialog.set_response_appearance("restore", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", lambda _d, resp: self._execute_restore(options) if resp == "restore" else None)
        dialog.present()

    def _execute_restore(self, options: RestoreOptions) -> None:
        self._begin_operation("Restoring Backup Safely…")
        engine = RestoreEngine(cancel_event=self._cancel_event)

        def _worker() -> None:
            res = engine.run(
                options,
                progress_cb=self._throttled_progress_cb,
                log_cb=lambda msg: GLib.idle_add(self._append_log, msg),
            )
            GLib.idle_add(self._finish_operation, res)

        threading.Thread(target=_worker, daemon=True).start()

    def _throttled_progress_cb(self, frac: float, text: str) -> None:
        now = time.monotonic()
        if frac not in (0.0, 1.0) and (now - self._last_progress_emit) < 0.25:
            return
        self._last_progress_emit = now
        elapsed = int(max(now - self._op_start_time, 0))
        mins, secs = divmod(elapsed, 60)
        GLib.idle_add(self._update_progress, frac, f"{text}  •  elapsed {mins:02d}:{secs:02d}")

    def _begin_operation(self, title: str) -> None:
        self._is_running = True
        self._op_start_time = time.monotonic()
        self._last_progress_emit = 0.0
        self._cancel_event = threading.Event()
        self._last_result = None
        self._log_buf.set_text("")
        self._progress_title.set_label(title)
        self._progress_sub.set_label("Initializing…")
        self._progress_bar.set_fraction(0.0)
        self._progress_bar.set_text("0%")
        self._open_report_btn.set_visible(False)
        self._cancel_btn.set_sensitive(True)
        self._start_backup_btn.set_sensitive(False)
        self._start_restore_btn.set_sensitive(False)
        self._verify_backup_btn.set_sensitive(False)
        self._stack.set_visible_child_name("progress")

    def _update_progress(self, frac: float, text: str) -> bool:
        clamped = max(0.0, min(1.0, frac))
        self._progress_bar.set_fraction(clamped)
        self._progress_bar.set_text(f"{int(clamped * 100)}%")
        self._progress_sub.set_label(text)
        return False

    def _finish_operation(self, res: OperationResult) -> bool:
        self._is_running = False
        self._last_result = res
        self._cancel_btn.set_sensitive(False)
        self._start_backup_btn.set_sensitive(self._selected_drive is not None)
        self._start_restore_btn.set_sensitive(self._selected_backup is not None)
        self._verify_backup_btn.set_sensitive(self._selected_backup is not None)

        if res.success:
            self._progress_title.set_label("Completed Successfully")
            self._progress_sub.set_label(res.message)
            self._progress_bar.set_fraction(1.0)
            self._progress_bar.set_text("100%")
            self._open_report_btn.set_visible(True)
            self._toast(res.message)
        elif res.cancelled:
            self._progress_title.set_label("Cancelled")
            self._progress_sub.set_label(res.message)
            self._toast("Operation cancelled.")
        else:
            self._progress_title.set_label("Failed")
            self._progress_sub.set_label(res.message)
            self._toast(f"Error: {res.message}")

        self._refresh_drives(auto_switch=False)
        return False

    def _on_cancel(self, *_args) -> None:
        if self._cancel_event is not None:
            self._cancel_event.set()
            self._cancel_btn.set_sensitive(False)
            self._append_log("Cancellation requested…")

    def _on_open_result_folder(self, *_args) -> None:
        res = self._last_result
        if not res:
            return
        target = res.report_path or res.rollback_dir or res.backup_dir
        if target and target.exists():
            Gio.AppInfo.launch_default_for_uri(target.as_uri(), None)

    def _show_about(self, *_args) -> None:
        about = Adw.AboutWindow(
            transient_for=self,
            application_name="Ubuntu Data Mover",
            application_icon="ubuntu-data-mover",
            version=__version__,
            comments=(
                "Safe, modular backup and restore tool for migrating Ubuntu 24.04 → 26.04 "
                "using external drives (NTFS, exFAT, ext4)."
            ),
            developer_name="Ubuntu Data Mover",
            license_type=Gtk.License.MIT_X11,
        )
        about.present()
