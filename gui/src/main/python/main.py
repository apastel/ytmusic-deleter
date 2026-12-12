import atexit
import logging
import re
import sys
import traceback
import webbrowser
from pathlib import Path

import error_reporter
import requests
import sentry_sdk
import ytmusic_deleter.actions as actions
import ytmusicapi.auth.oauth.exceptions
import ytmusicapi.exceptions
from app_settings import PUBLIC_SETTINGS
from browser_auth_dialog import BrowserAuthDialog
from generated.ui_main_window import Ui_MainWindow
from library_dialogs.delete_uploads_dialog import DeleteUploadsDialog
from playlist_dialogs.add_all_to_library_dialog import AddAllToLibraryDialog
from playlist_dialogs.add_all_to_playlist_dialog import AddAllToPlaylistDialog
from playlist_dialogs.remove_dupes_dialogs.remove_duplicates_dialog import RemoveDuplicatesDialog
from playlist_dialogs.sort_playlists_dialog import SortPlaylistsDialog
from progress_dialog import ProgressDialog
from progress_worker_dialog import ProgressWorkerDialog
from PySide6.QtCore import QCoreApplication
from PySide6.QtCore import QEvent
from PySide6.QtCore import QObject
from PySide6.QtCore import QProcess
from PySide6.QtCore import QRect
from PySide6.QtCore import QRunnable
from PySide6.QtCore import QSettings
from PySide6.QtCore import Qt
from PySide6.QtCore import QThread
from PySide6.QtCore import QThreadPool
from PySide6.QtCore import Signal
from PySide6.QtCore import Slot
from PySide6.QtGui import QIcon
from PySide6.QtGui import QImage
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QApplication
from PySide6.QtWidgets import QDialog
from PySide6.QtWidgets import QLabel
from PySide6.QtWidgets import QMainWindow
from PySide6.QtWidgets import QMessageBox
from PySide6.QtWidgets import QProxyStyle
from PySide6.QtWidgets import QStyle
from report_preview_dialog import DebugReportPreviewDialog
from sentry_sdk.integrations.logging import LoggingIntegration
from settings_dialog import SettingsDialog
from ytmusic_deleter import common
from ytmusic_deleter.cli import configure_logging
from ytmusic_deleter.update_checker import check_for_update
from ytmusicapi.auth.types import AuthType

from common import APP_DATA_PATH

RELEASES_URL = "https://github.com/apastel/ytmusic-deleter/releases"


class UpdateCheckSignals(QObject):
    update_available = Signal(str)


class UpdateCheckTask(QRunnable):
    def __init__(self, current_version, signals):
        super().__init__()
        self.current_version = current_version
        self.signals = signals

    @Slot()
    def run(self):
        try:
            latest_version = check_for_update(self.current_version)
        except (requests.RequestException, ValueError):
            logging.exception("Failed to check for application updates.")
            return
        if latest_version:
            self.signals.update_available.emit(latest_version)


def get_resource_path(relative_path):
    if getattr(sys, "frozen", False):
        base_path = Path(sys._MEIPASS)
    else:
        base_path = Path(__file__).resolve().parent.parent
    return str(base_path / relative_path)


class InternalCommandWorker(QObject):
    finished = Signal()
    error = Signal(str)
    output = Signal(str)
    progress_changed = Signal(int, str)  # (percent, description)

    def __init__(self, ytmusic, args):
        super().__init__()
        self.ytmusic = ytmusic
        self.args = args
        self.cancelled = False

    def cancel(self):
        self.cancelled = True

    @Slot()
    def run(self):
        try:
            import logging as logging_module

            # Create a custom logging handler to emit log messages as signals
            class SignalHandler(logging_module.Handler):
                def __init__(self, worker):
                    super().__init__()
                    self.worker = worker

                def emit(self, record):
                    try:
                        msg = self.format(record)
                        self.worker.output.emit(msg)
                    except Exception:
                        pass

            # Add signal handler to root logger
            signal_handler = SignalHandler(self)
            signal_handler.setFormatter(logging_module.Formatter("[%(levelname)s] %(message)s"))
            root_logger = logging_module.getLogger()
            root_logger.addHandler(signal_handler)
            self._signal_handler = signal_handler  # Save reference for cleanup

            # Set up progress callback to emit signals
            def on_progress(percent, desc):
                self.progress_changed.emit(percent, desc)
                self.output.emit(f"[PROGRESS] {desc} ({percent}%)")

            from ytmusic_deleter.progress import set_progress_callback

            set_progress_callback(on_progress)

            # Set up logging to capture messages
            from ytmusic_deleter import progress as progress_module

            progress_module.set_static_progress(False)  # Disable static progress logging since we have GUI

            context = actions.ActionContext(self.ytmusic, static_progress=False, cancelled=lambda: self.cancelled)
            command = self.args[0] if self.args else None
            cmd_args = self.args[1:]

            if command == "delete-uploads":
                add_to_library = "-a" in cmd_args or "--add-to-library" in cmd_args
                score_cutoff = 90
                for i, arg in enumerate(cmd_args):
                    if arg in ["-s", "--score-cutoff"] and i + 1 < len(cmd_args):
                        try:
                            score_cutoff = int(cmd_args[i + 1])
                        except ValueError:
                            pass
                actions.delete_uploads(context, add_to_library=add_to_library, score_cutoff=score_cutoff)
            elif command == "remove-library":
                actions.remove_library(context)
            elif command == "delete-playlists":
                actions.delete_playlists(context)
            elif command == "unlike-all":
                actions.unlike_all(context)
            elif command == "delete-history":
                actions.delete_history(context)
            elif command == "delete-all":
                actions.delete_all(context)
            elif command == "sort-playlist":
                # sort-playlist expects playlist title(s), followed by options.
                if len(cmd_args) < 1:
                    raise ValueError("sort-playlist requires a playlist title")
                playlist_titles = []
                custom_sort = []
                i = 0
                while i < len(cmd_args):
                    arg = cmd_args[i]
                    if arg in ["--custom-sort", "-c"] and i + 1 < len(cmd_args):
                        custom_sort.append(cmd_args[i + 1])
                        i += 2
                    elif arg in ["--shuffle", "-s", "--reverse", "-r"]:
                        i += 1
                    else:
                        playlist_titles.append(arg)
                        i += 1
                if not playlist_titles:
                    raise ValueError("sort-playlist requires a playlist title")
                shuffle = "--shuffle" in cmd_args or "-s" in cmd_args
                reverse = "--reverse" in cmd_args or "-r" in cmd_args
                actions.sort_playlist(context, shuffle, tuple(playlist_titles), tuple(custom_sort), reverse)
            elif command == "remove-duplicates":
                # remove-duplicates expects: ['remove-duplicates', playlist_title, '--exact' or '--fuzzy', '--score-cutoff N']
                if len(cmd_args) < 1:
                    raise ValueError("remove-duplicates requires a playlist title")
                playlist_title = cmd_args[0]
                exact = "--exact" in cmd_args or "-e" in cmd_args
                fuzzy = "--fuzzy" in cmd_args or "-f" in cmd_args
                score_cutoff = 80
                for i, arg in enumerate(cmd_args):
                    if arg in ["--score-cutoff", "-s"] and i + 1 < len(cmd_args):
                        try:
                            score_cutoff = int(cmd_args[i + 1])
                        except ValueError:
                            pass
                actions.remove_duplicates(context, playlist_title, exact, fuzzy, score_cutoff)
            elif command == "add-all-to-playlist":
                # add-all-to-playlist expects: ['add-all-to-playlist', '--library' or '--uploads', '--max-playlist-size N']
                library = "--library" in cmd_args or "-l" in cmd_args
                uploads = "--uploads" in cmd_args or "-u" in cmd_args
                max_playlist_size = 5000
                for i, arg in enumerate(cmd_args):
                    if arg in ["--max-playlist-size", "-m"] and i + 1 < len(cmd_args):
                        try:
                            max_playlist_size = int(cmd_args[i + 1])
                        except ValueError as err:
                            raise ValueError("Max playlist size must be a positive integer.") from err
                actions.add_all_to_playlist(context, library, uploads, max_playlist_size)
            elif command == "add-all-to-library":
                # add-all-to-library expects: ['add-all-to-library', playlist_title_or_id]
                if len(cmd_args) < 1:
                    raise ValueError("add-all-to-library requires a playlist title or ID")
                playlist_title_or_id = cmd_args[0]
                actions.add_all_to_library(context, playlist_title_or_id)
            else:
                raise ValueError(f"Unknown internal command: {command}")
        except Exception as e:
            self.error.emit(str(e))
            logging.exception(f"Error running internal command: {e}")
        finally:
            # Clean up logging handler
            import logging as logging_module

            if hasattr(self, "_signal_handler"):
                root_logger = logging_module.getLogger()
                root_logger.removeHandler(self._signal_handler)
                self._signal_handler = None
            self.finished.emit()


def is_frozen():
    return getattr(sys, "frozen", False)


progress_re = re.compile(r"Total complete: (\d+)%")
item_processing_re = re.compile(r"(Processing .+)")


class MainWindow(QMainWindow, Ui_MainWindow):
    def __init__(self):
        super().__init__()

        # Initialize settings
        self.settings = QSettings(PUBLIC_SETTINGS.app_name, PUBLIC_SETTINGS.app_name)
        try:
            self.resize(self.settings.value("mainwindow/size"))
            self.move(self.settings.value("mainwindow/pos"))
        except Exception:
            pass
        self.load_settings()

        # Ensure directory exists where we're storing logs and writing creds
        Path(self.log_dir).mkdir(parents=True, exist_ok=True)
        Path(self.credential_dir).mkdir(parents=True, exist_ok=True)
        self.account_photo_dir.mkdir(parents=True, exist_ok=True)

        # Initialize logging using the same log file as the CLI.
        self.log_file_path = configure_logging(
            self.log_dir, no_logfile=False, verbose=self.verbose_logging, stream=sys.stdout
        )

        # Initailize UI from generated files
        self.setupUi(self)
        self.p = None
        self.remove_duplicates_dialog = None

        self.centralWidget.installEventFilter(self)
        self.photo_button_stylesheet = self.accountPhotoButton.styleSheet()
        self.signOutButton.setStyleSheet(
            "QPushButton { background-color: #666666; border-radius: 20px; border: 1px solid; }"
        )
        self.accountNameLabel.setStyleSheet("QLabel { border: none; color: black; }")
        self.channelHandleLabel.setStyleSheet("QLabel { border: none; color: black; }")
        self.accountWidgetCloseButton.setStyleSheet(
            "QPushButton { border: none; background-color: none; color: black; }"
        )
        self.accountPhotoButton.clicked.connect(self.account_button_clicked)
        self.signOutButton.clicked.connect(self.sign_out)
        self.accountWidgetCloseButton.clicked.connect(self.accountWidget.close)
        self.actionSettings.triggered.connect(self.open_settings_clicked)
        self.actionExit.triggered.connect(QCoreApplication.quit)
        self.reportButton.clicked.connect(self.on_report_issue_clicked)
        self.removeLibraryButton.clicked.connect(self.prepare_to_invoke)
        self.deleteUploadsButton.clicked.connect(self.prepare_to_invoke)
        self.deletePlaylistsButton.clicked.connect(self.prepare_to_invoke)
        self.unlikeAllButton.clicked.connect(self.prepare_to_invoke)
        self.deleteHistoryButton.clicked.connect(self.prepare_to_invoke)
        self.deleteAllButton.clicked.connect(self.prepare_to_invoke)
        self.sortPlaylistButton.clicked.connect(self.prepare_to_invoke)
        self.removeDupesButton.clicked.connect(self.prepare_to_invoke)
        self.addAllToPlaylistButton.clicked.connect(self.prepare_to_invoke)
        self.addAllToLibraryButton.clicked.connect(self.prepare_to_invoke)

        # Create donate button
        self.donateLabel = ClickableLabel(self.centralWidget, "https://www.buymeacoffee.com/jewbix.cube")
        self.donateLabel.setObjectName("donateLabel")
        self.donateLabel.setGeometry(QRect(40, 30, 260, 50))
        base_url = "https://img.buymeacoffee.com/button-api/"
        params = {
            "text": "Buy me a beer",
            "emoji": "🍺",
            "slug": "jewbix.cube",
            "button_colour": "FFDD00",
            "font_colour": "000000",
            "font_family": "Cookie",
            "outline_colour": "000000",
            "coffee_colour": "ffffff",
        }
        try:
            r = requests.get(base_url, params=params)
            r.raise_for_status()
            img = QImage()
            img.loadFromData(r.content)
            self.donateLabel.setPixmap(QPixmap.fromImage(img))
        except requests.exceptions.RequestException as e:
            self.message(f"Error getting image for donate button: {e}")
            self.donateLabel.setText("Click me to donate 5 bucks!")
        self.donateLabel.setToolTip("If this tool saved you a lot of time, consider buying me a beer!")

        self.signInButton.clicked.connect(self.prompt_for_auth)
        self.accountWidget.hide()

        self.add_to_library = False

        self.update_buttons()

        self.message(f"GUI version: {PUBLIC_SETTINGS.version}")
        self.message(f"Log file path: {self.log_file_path}")

        if self.check_updates_on_startup:
            self.update_check_signals = UpdateCheckSignals(self)
            self.update_check_signals.update_available.connect(self.show_update_available)
            QThreadPool.globalInstance().start(UpdateCheckTask(PUBLIC_SETTINGS.version, self.update_check_signals))

    def eventFilter(self, obj, event):
        """Closes accountWidget when clicking outside of it."""
        # Alternative to this is setting the Qt.Popup flag but that causes
        # the accountWidget to appear way outside the bounds of the app.
        if obj == self.centralWidget and event.type() == QEvent.Type.MouseButtonRelease:
            if not self.accountWidget.geometry().contains(event.position().toPoint()):
                self.accountWidget.close()
        return super().eventFilter(obj, event)

    def is_signed_in(self, display_message=False) -> bool:
        """Check if user is signed in. If true, display their account info."""
        try:
            # Check for browser.json / oauth.json
            self.message(f"Checking auth file at: {self.auth_file_path}")
            self.ytmusic = ytmusicapi.YTMusic(
                str(self.auth_file_path),
                oauth_credentials=ytmusicapi.OAuthCredentials(
                    client_id=self.client_id,
                    client_secret=self.client_secret,
                ),
            )
            # Check that credential is still valid
            try:
                self.ytmusic.get_library_playlists(limit=1)
            except Exception as e:
                self.message("Your credentials are invalid or may be expired. Try signing out and signing back in.")
                # Show error dialog to the user
                QMessageBox.critical(
                    self,
                    "Authentication Error",
                    "Your credentials are invalid or may be expired. Try signing out and signing back in.",
                )
                self.sign_out()
                raise ytmusicapi.exceptions.YTMusicUserError(
                    "Your credentials are invalid or may be expired. Try signing out and signing back in."
                ) from e
        except ytmusicapi.exceptions.YTMusicUserError:
            # User is not signed in
            if display_message:
                self.message("Click the 'Sign In' button to connect to your account.")
            return False

        # Display account name in popover
        try:
            account_info: dict = self.ytmusic.get_account_info()
        except Exception:
            message = "Failed to get user's account info. Displaying generic account info instead."
            self.message(message)
            account_info = {
                "accountName": "Unknown User",
            }

        account_name = account_info["accountName"]
        self.accountNameLabel.setText(account_name)
        channel_handle = account_info.get("channelHandle")
        self.channelHandleLabel.setText(f"({channel_handle})" if channel_handle else "")

        # Display account photo or stock photo
        if account_info.get("accountPhotoUrl"):
            response = requests.get(account_info["accountPhotoUrl"])
            pixmap = QPixmap()
            pixmap.loadFromData(response.content)
        else:
            pixmap = QPixmap(get_resource_path("icons/person.png"))

        pixmap = pixmap.scaled(
            self.accountPhotoButton.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        photo_path: Path = self.account_photo_dir / "account_photo.jpg"
        pixmap.save(str(photo_path))
        background_photo_style = f"\nQPushButton {{ background-image: url({photo_path.as_posix()}); }}"
        self.accountPhotoButton.setIcon(QIcon())
        self.accountPhotoButton.setStyleSheet(self.photo_button_stylesheet + background_photo_style)

        if display_message:
            auth_str = "OAuth" if self.ytmusic.auth_type == AuthType.OAUTH_CUSTOM_CLIENT else "browser authentication"
            self.message(f"Signed in using {auth_str} as {account_name!r}")

        return True

    def update_buttons(self, display_message=True):
        """Update the display status of the buttons when initializing or signing in/out"""
        is_signed_in = self.is_signed_in(display_message)
        self.accountPhotoButton.setVisible(is_signed_in)
        self.signInButton.setVisible(not is_signed_in)
        self.removeLibraryButton.setEnabled(is_signed_in)
        self.deleteUploadsButton.setEnabled(is_signed_in)
        self.deletePlaylistsButton.setEnabled(is_signed_in)
        self.unlikeAllButton.setEnabled(is_signed_in)
        self.deleteHistoryButton.setEnabled(is_signed_in)
        self.deleteAllButton.setEnabled(is_signed_in)
        self.sortPlaylistButton.setEnabled(is_signed_in)
        self.removeDupesButton.setEnabled(is_signed_in)
        self.addAllToPlaylistButton.setEnabled(is_signed_in)
        self.addAllToLibraryButton.setEnabled(is_signed_in)

    @Slot()
    def account_button_clicked(self):
        """Hide/show accountWidget when clicking profile photo"""
        if self.accountWidget.isVisible():
            self.accountWidget.hide()
        else:
            self.accountWidget.show()

    @Slot()
    def sign_out(self):
        self.message(f"Deleting auth file at: {self.auth_file_path}")
        Path.unlink(self.auth_file_path)
        del self.ytmusic
        self.message("Signed out of YTMusic Deleter.")
        self.accountWidget.hide()
        self.accountPhotoButton.hide()
        self.signInButton.show()
        self.update_buttons(False)

    @Slot()
    def prompt_for_auth(self):
        self.message("Showing login prompt.")
        if self.oauth_enabled:
            oauth = ytmusicapi.OAuthCredentials(
                client_id=self.client_id,
                client_secret=self.client_secret,
            )
            try:
                code = oauth.get_code()
            except (
                ytmusicapi.auth.oauth.exceptions.BadOAuthClient,
                ytmusicapi.auth.oauth.exceptions.UnauthorizedOAuthClient,
            ) as e:
                self.message(str(e))
                raise

            url_prompt = QMessageBox(self)
            url_prompt.setWindowTitle("Link Your Google Account")
            url_prompt.setIcon(QMessageBox.Icon.Information)
            url = f"{code['verification_url']}?user_code={code['user_code']}"
            url_prompt.setText(
                f"Go to <a href={url!r}>{url}</a>, follow the instructions, and click OK in this window when done."
            )
            url_prompt.exec()

            try:
                raw_token = oauth.token_from_code(code["device_code"])
                ref_token = ytmusicapi.auth.oauth.RefreshingToken(credentials=oauth, **raw_token)
                # store the token in oauth.json
                ref_token.store_token(self.auth_file_path)
                if self.is_signed_in():
                    self.message("Successfully signed in.")
                else:
                    self.message("Failed to sign in. Try again.")
            except Exception as e:
                logging.exception(e)
                self.message("Failed to sign in. Try again.\n" + str(e))

            self.update_buttons()
        else:
            self.auth_dialog = BrowserAuthDialog(self)
            self.auth_dialog.show()

    @Slot()
    def open_settings_clicked(self):
        self.settings_dialog = SettingsDialog(self)
        self.settings_dialog.save_settings_signal.connect(self.save_settings)
        self.settings_dialog.exec()

    @Slot()
    def prepare_to_invoke(self):
        button_text = self.sender().text()
        self.message(f"{button_text} clicked.")
        # Turn "Remove Library" into "remove-library" for example
        self.show_dialog([button_text.lower().replace(" ", "-")])

    def show_dialog(self, args: list[str]):
        if self.p is None and self.is_signed_in():
            match args[0]:
                case "delete-uploads":
                    self.delete_uploads_dialog = DeleteUploadsDialog(self)
                    self.delete_uploads_dialog.show()

                case "sort-playlist":
                    please_wait_dialog = ProgressWorkerDialog("Loading your playlists", self)

                    def load_window():
                        self.remove_duplicates_dialog = SortPlaylistsDialog(self)
                        self.remove_duplicates_dialog.show()

                    please_wait_dialog.run(load_window)

                case "remove-duplicates":
                    please_wait_dialog = ProgressWorkerDialog("Loading your playlists", self)

                    def load_window():
                        self.remove_duplicates_dialog = RemoveDuplicatesDialog(self)
                        self.remove_duplicates_dialog.show()

                    please_wait_dialog.run(load_window)

                case "add-all-to-playlist":
                    self.remove_duplicates_dialog = AddAllToPlaylistDialog(self)
                    self.remove_duplicates_dialog.show()

                case "add-all-to-library":
                    please_wait_dialog = ProgressWorkerDialog("Loading your playlists", self)

                    def load_window():
                        self.remove_duplicates_dialog = AddAllToLibraryDialog(self)
                        self.remove_duplicates_dialog.show()

                    please_wait_dialog.run(load_window)

                case _:
                    self.message("Showing confirmation dialog")
                    if self.confirm(args) == QMessageBox.StandardButton.Ok:
                        if args[0] == "delete-uploads" and self.add_to_library:
                            args += ["-a"]
                            self.add_to_library_checked(False)
                        self.launch_process(args)

    def confirm(self, args: list[str]):
        confirmation_dialog = QMessageBox()
        confirmation_dialog.setIcon(QMessageBox.Icon.Warning)
        if args[0] == "remove-library":
            text = "This will remove all your library songs and albums. This will not delete your uploads."
        elif args[0] == "delete-playlists":
            text = "This will delete all your playlists, which may also include playlists in regular YouTube.com that have music."
        elif args[0] == "unlike-all":
            text = (
                "This will reset all your liked songs back to neutral.\n\n"
                "You will see many [WARNING] messages in the log as it takes several "
                "retries for the API to unlike a song."
            )
        elif args[0] == "delete-history":
            text = (
                "This will delete your play history. This does not currently work with brand accounts.\n\n"
                "Note that the API can only retrieve 200 history items at a time, so the process "
                "will appear to start over and repeat multiple times as necessary until all history is deleted."
            )
        elif args[0] == "delete-all":
            text = (
                "This will run Remove Library, Delete Uploads, Delete Playlists, Unlike All Songs, and Delete History."
            )
        else:
            raise ValueError("Unexpected argument provided to confirmation window.")
        confirmation_dialog.setText(f"{text}")
        confirmation_dialog.setInformativeText("Are you sure you want to continue?")
        confirmation_dialog.setWindowTitle("Alert")
        confirmation_dialog.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        return confirmation_dialog.exec()

    def launch_process(self, args: list[str]):
        # Try internal command execution first
        if self.launch_internal(args):
            return

    def launch_internal(self, args: list[str]) -> bool:
        if not args:
            return False

        self.progress_dialog = ProgressDialog(self)
        self.progress_dialog.show()

        self._internal_thread = QThread()
        self._internal_worker = InternalCommandWorker(self.ytmusic, args)
        self._internal_worker.moveToThread(self._internal_thread)
        self._internal_thread.started.connect(self._internal_worker.run)
        self._internal_worker.finished.connect(self._internal_thread.quit)
        self._internal_worker.finished.connect(self.process_finished)
        self._internal_worker.error.connect(self._on_internal_error)
        self._internal_worker.output.connect(self._on_internal_output)
        self._internal_worker.progress_changed.connect(self._on_internal_progress)
        self._internal_thread.finished.connect(self._internal_thread.deleteLater)
        self._internal_thread.start()

        self.message(f"Executing internal command: {args[0]}")
        return True

    @Slot(int, str)
    @Slot(int, str)
    def _on_internal_progress(self, percent: int, desc: str):
        """Update progress bar from worker thread signals."""
        if hasattr(self, "progress_dialog") and self.progress_dialog is not None:
            try:
                if hasattr(self.progress_dialog, "progressBar"):
                    self.progress_dialog.progressBar.setValue(percent)
                if hasattr(self.progress_dialog, "itemLine"):
                    self.progress_dialog.itemLine.setText(desc)
            except Exception:
                pass

    @Slot(str)
    def _on_internal_output(self, msg: str):
        self.message(msg, log=False)

    @Slot(str)
    def _on_internal_error(self, err_msg: str):
        self.message(f"Internal command error: {err_msg}")
        self.progress_dialog.close()

    @Slot()
    def add_to_library_checked(self, is_checked):
        if is_checked:
            self.add_to_library = True
        else:
            self.add_to_library = False

    def _on_action_progress(self, percent, desc):
        if hasattr(self, "progress_dialog") and self.progress_dialog is not None:
            try:
                self.progress_dialog.progressBar.setValue(percent)
                self.progress_dialog.itemLine.setText(desc)
            except Exception:
                pass

    @Slot()
    def handle_stderr(self):
        if self.p is not None:
            data = self.p.readAllStandardError()
            stderr = bytes(data).decode("ISO-8859-1")
            percent_complete = self.get_percent_complete(stderr)
            if percent_complete:
                self.progress_dialog.progressBar.setValue(percent_complete)
            item_processing = self.get_item_processing(stderr)
            if item_processing:
                self.progress_dialog.itemLine.setText(item_processing)
            self.message(stderr)

    def handle_state(self, state):
        states = {
            QProcess.ProcessState.NotRunning: "Not running",
            QProcess.ProcessState.Starting: "Starting",
            QProcess.ProcessState.Running: "Running",
        }
        state_name = states[state]
        self.message(f"State changed: {state_name}")

    @Slot()
    def process_finished(self):
        self.progress_dialog.close()
        self.message("Process finished.")
        self.p = None

    def message(self, msg, exc_info=None, log=True, extra=None):
        msg = msg.rstrip()  # Remove extra newlines
        self.consoleTextArea.appendPlainText(msg)
        if not log or not msg:
            return

        logging_extra = extra or {}
        if isinstance(exc_info, tuple) and len(exc_info) >= 2:
            exc_value = exc_info[1]
            if getattr(exc_value, common.SKIP_SENTRY_ATTR, False):
                logging_extra = {**logging_extra, **common.SKIP_SENTRY_EXTRA}

        if exc_info:
            logging.error(msg, exc_info=exc_info, extra=logging_extra or None)
        else:
            logging.info(msg, extra=logging_extra or None)

    def get_percent_complete(self, output):
        """
        Matches lines using the progress_re regex,
        returning a single integer for the % progress.
        """
        m = progress_re.search(output)
        if m:
            percent_complete = m.group(1)
            return int(percent_complete)

    def get_item_processing(self, output):
        m = item_processing_re.search(output)
        if m:
            return m.group(1)

    @Slot()
    def save_settings(self):
        self.settings.setValue("verbose_logging", self.settings_dialog.verboseCheckBox.isChecked())
        self.settings.setValue(
            "check_updates_on_startup", self.settings_dialog.checkUpdatesOnStartupCheckBox.isChecked()
        )
        self.settings.setValue("oauth_enabled", self.settings_dialog.oauthCheckbox.isChecked())
        self.settings.setValue("client_id", self.settings_dialog.clientIdInput.text().strip())
        self.settings.setValue("client_secret", self.settings_dialog.clientSecretInput.text().strip())
        self.load_settings()
        self.update_buttons()

    def load_settings(self):
        self.log_dir = APP_DATA_PATH / "logs"
        self.credential_dir = APP_DATA_PATH / "credentials"
        self.account_photo_dir = APP_DATA_PATH / "resources"
        self.verbose_logging = self.settings.value("verbose_logging", False, type=bool)
        self.check_updates_on_startup = self.settings.value("check_updates_on_startup", True, type=bool)
        self.oauth_enabled = self.settings.value("oauth_enabled", False, type=bool)
        self.client_id = self.settings.value("client_id", "", type=str)
        self.client_secret = self.settings.value("client_secret", "", type=str)

        logging.getLogger().setLevel(logging.DEBUG if self.verbose_logging else logging.INFO)
        self.auth_file_path = Path(
            self.credential_dir / (common.OAUTH_FILENAME if self.oauth_enabled else common.BROWSER_FILENAME)
        )

    @Slot(str)
    def show_update_available(self, latest_version):
        from html import escape

        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Information)
        dialog.setWindowTitle("Update Available")
        dialog.setText(
            f"A new version ({escape(latest_version)}) is available.<br><br>"
            f"<a href={RELEASES_URL!r}>View releases on GitHub</a>"
        )
        dialog.setTextFormat(Qt.TextFormat.RichText)
        dialog.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
        dialog.exec()

    def on_report_issue_clicked(self):
        # Read the app log file
        log_preview = error_reporter.read_app_log(self.log_file_path)
        self.message(f"Read {len(log_preview)} bytes from log file for error report.")

        dialog = DebugReportPreviewDialog(log_preview)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            title = dialog.get_user_title()
            description = dialog.get_user_description()
            contact = dialog.get_user_contact()
            app_log = dialog.get_edited_logs()

            yt_auth: ytmusicapi.YTMusic | None = self.ytmusic if hasattr(self, "ytmusic") else None

            def send_report():
                return error_reporter.send_debug_report(self, yt_auth, app_log, title, description, contact)

            def on_report_sent(result):
                if isinstance(result, Exception):
                    logging.exception("Failed to send debug report", exc_info=result)
                    QMessageBox.warning(
                        self,
                        "Report Failed",
                        "Failed to send the debug report. Please copy the logs from the Console Log and report the"
                        " issue on GitHub or Discord.",
                    )
                elif result:
                    QMessageBox.information(
                        self, "Report Sent", f"Thank you! Your report has been sent.\nReference ID: {result}"
                    )
                else:
                    QMessageBox.warning(
                        self,
                        "Report Failed",
                        "Failed to send the debug report. Please copy the logs from the Console Log and report the"
                        " issue on GitHub or Discord.",
                    )

            progress = ProgressWorkerDialog("Building and sending debug report", self)
            progress.run(send_report, on_report_sent)

    def add_debug_context_to_sentry_event(self, event, hint):
        yt_auth: ytmusicapi.YTMusic | None = self.ytmusic if hasattr(self, "ytmusic") else None
        app_log = error_reporter.read_app_log(self.log_file_path)
        return error_reporter.add_debug_context_to_sentry_event(event, hint, yt_auth, app_log)


class AppContext:
    def __init__(self):

        self.app = QApplication(sys.argv)
        self.window = None
        sys.excepthook = self.log_unhandled_exception

        icon_path = get_resource_path("icons/Icon.ico")
        app_icon = QIcon(icon_path)
        self.app.setWindowIcon(app_icon)

        self.window = MainWindow()
        self.window.setWindowIcon(app_icon)

        # Setup Sentry if DSN is available and frozen
        if is_frozen() and PUBLIC_SETTINGS.sentry_dsn:
            sentry_sdk.init(
                dsn=PUBLIC_SETTINGS.sentry_dsn,
                release=PUBLIC_SETTINGS.version,
                environment="production",
                integrations=[LoggingIntegration(event_level=logging.ERROR)],
                before_send=self.window.add_debug_context_to_sentry_event,
            )

    def log_unhandled_exception(self, exc_type, exc_value, exc_traceback):
        exc_info = (exc_type, exc_value, exc_traceback)
        message = "An unexpected error occurred. Check the details below for troubleshooting."

        if self.window is not None and hasattr(self.window, "consoleTextArea"):
            self.window.message(message, exc_info=exc_info)
        else:
            logging.error(message, exc_info=exc_info)

        dialog = QMessageBox()
        dialog.setIcon(QMessageBox.Icon.Critical)
        dialog.setWindowTitle("Application Error")
        dialog.setText(message)
        dialog.setInformativeText(
            "If this keeps happening, try uninstalling YTMusic Deleter and removing its user data before reinstalling. "
            "On Windows, choose 'Delete user data' in the uninstaller. "
            f"User data folder: {APP_DATA_PATH}"
        )
        dialog.setDetailedText("".join(traceback.format_exception(*exc_info)))
        dialog.exec()

    def run(self):
        self.app.setStyle("Fusion")
        self.app.setStyle(InstantToolTipStyle(self.app.style()))
        self.window.show()
        return self.app.exec()


class InstantToolTipStyle(QProxyStyle):
    def styleHint(self, hint, option=None, widget=None, returnData=None):
        if hint == QStyle.StyleHint.SH_ToolTip_WakeUpDelay:
            return 0
        return super().styleHint(hint, option, widget, returnData)


class ClickableLabel(QLabel):
    def __init__(self, parent, link):
        QLabel.__init__(self, parent)
        self.link = link

    def mousePressEvent(self, event):
        webbrowser.open(self.link)


def flush_sentry():
    sentry_sdk.flush()


atexit.register(flush_sentry)

if __name__ == "__main__":
    appctxt = AppContext()
    appctxt.run()
