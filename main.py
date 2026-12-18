import csv
import ftplib
import io
import json
import os
import re
import subprocess
import sys
import tkinter as tk
import requests
import uuid as uuid_module

from tkinter import ttk, filedialog, messagebox
from datetime import datetime
from decimal import Decimal, InvalidOperation


# ======================================================
# FTP CONNECTION
# ======================================================

class FTPConnection:
    """Handle FTP connection, disconnection and remote file listing."""

    def __init__(self):
        self.client = None

    def connect(self, host, username, password, port=21, timeout=10):
        """Connect and log in to an FTP server."""

        self.disconnect()
        ftp = ftplib.FTP()

        try:
            ftp.connect(host, port, timeout=timeout)
            ftp.login(username, password)
            ftp.set_pasv(True)

        except ftplib.all_errors:
            ftp.close()
            raise

        self.client = ftp
        return ftp.getwelcome()

    def disconnect(self):
        """Close the current FTP connection."""

        if self.client is None:
            return

        ftp = self.client
        self.client = None

        try:
            ftp.quit()
        except ftplib.all_errors:
            ftp.close()

    def is_connected(self):
        """Check whether the FTP connection is active."""

        if self.client is None:
            return False

        try:
            self.client.voidcmd("NOOP")
            return True

        except ftplib.all_errors:
            self.client.close()
            self.client = None
            return False

    def list_files(self):
        """Retrieve remote files."""

        if not self.is_connected():
            raise ConnectionError("There is no active FTP connection.")

        try:
            entries = list(self.client.mlsd())
            return self._format_mlsd_entries(entries)

        except ftplib.all_errors:
            return self._list_with_nlst()

    def read_file(self, filename):
        """Download a remote file into memory."""

        if not self.is_connected():
            raise ConnectionError("There is no active FTP connection.")

        file_data = io.BytesIO()

        self.client.retrbinary(
            f"RETR {filename}",
            file_data.write
        )

        return file_data.getvalue()

    def _format_mlsd_entries(self, entries):

        rows = []

        for remote_name, facts in entries:

            if facts.get("type", "file").lower() != "file":
                continue

            filename = remote_name.rsplit("/", 1)[-1]

            extension = (
                filename.rsplit(".", 1)[-1]
                if "." in filename else ""
            )

            file_type = extension.upper() if extension else "FILE"

            try:
                file_size = f"{int(facts.get('size')):,} B"
            except (TypeError, ValueError):
                file_size = "Unknown"

            modified = self._format_timestamp(
                facts.get("modify", "")
            )

            rows.append((
                filename,
                file_type,
                file_size,
                modified,
                "Pending"
            ))

        return rows

    def _list_with_nlst(self):
        """Fallback listing for servers without MLSD support."""

        rows = []
        current_directory = self.client.pwd()

        for remote_path in self.client.nlst():

            filename = remote_path.rstrip("/").rsplit("/", 1)[-1]

            if filename in ("", ".", ".."):
                continue

            try:
                size = self.client.size(remote_path)

            except ftplib.all_errors:

                try:
                    self.client.cwd(remote_path)

                except ftplib.all_errors:
                    size = None

                else:
                    self.client.cwd(current_directory)
                    continue

            extension = (
                filename.rsplit(".", 1)[-1]
                if "." in filename else ""
            )

            file_type = extension.upper() if extension else "FILE"

            file_size = (
                f"{int(size):,} B"
                if size is not None else "Unknown"
            )

            modified = self._get_modified_time(remote_path)

            rows.append((
                filename,
                file_type,
                file_size,
                modified,
                "Pending"
            ))

        return rows

    def _get_modified_time(self, remote_path):

        try:
            response = self.client.sendcmd(f"MDTM {remote_path}")
            timestamp = response.split()[-1]

            return self._format_timestamp(timestamp)

        except ftplib.all_errors:
            return "Unknown"

    @staticmethod
    def _format_timestamp(value):

        try:
            modified = datetime.strptime(
                value[:14],
                "%Y%m%d%H%M%S"
            )

            return modified.strftime("%Y-%m-%d %H:%M")

        except (TypeError, ValueError):
            return "Unknown"


# ======================================================
# SALES DATA VALIDATOR
# Existing validation logic is retained for future use.
# ======================================================


class ValidationContext:
    """Hold the information passed between validation handlers."""

    def __init__(self, filename, file_data):
        self.filename = filename
        self.file_data = file_data
        self.text = None


class ValidationHandler:
    """Base class for handlers in the validation chain."""

    def __init__(self, next_handler=None):
        self.next_handler = next_handler

    def set_next(self, handler):
        self.next_handler = handler
        return handler

    def handle(self, context, validator):
        errors, continue_chain = self.validate(context, validator)

        if self.next_handler and continue_chain:
            errors.extend(self.next_handler.handle(context, validator))

        return errors

    def validate(self, context, validator):
        raise NotImplementedError("Subclasses must implement validate().")


class FilenameValidationHandler(ValidationHandler):
    """Check the filename format and timestamp."""

    def validate(self, context, validator):
        errors = validator.validate_filename(context.filename)
        return errors, not errors


class EmptyFileValidationHandler(ValidationHandler):
    """Check whether the downloaded file contains data."""

    def validate(self, context, validator):
        errors = validator.validate_empty_file(context.file_data)
        return errors, not errors


class EncodingValidationHandler(ValidationHandler):
    """Decode the file as UTF-8 before CSV validation."""

    def validate(self, context, validator):
        context.text, errors = validator.validate_encoding(
            context.file_data
        )
        return errors, not errors


class CSVContentValidationHandler(ValidationHandler):
    """Validate the CSV header and its data rows."""

    def validate(self, context, validator):
        errors = []

        try:
            reader = csv.reader(
                io.StringIO(context.text, newline=""),
                strict=True
            )

            headers = next(reader, None)

            if headers is None or not any(
                header.strip() for header in headers
            ):
                return ["The CSV file is missing its header row."], False

            header_errors, header_positions = (
                validator.validate_headers(headers)
            )
            errors.extend(header_errors)
            errors.extend(
                validator.validate_rows(reader, header_positions)
            )

        except csv.Error as error:
            errors.append(f"Malformed CSV structure: {error}")

        return errors, False


class DataValidation:
    """Validate sensor CSV files using Chain of Responsibility."""

    def __init__(self):
        # Each handler performs one validation stage and passes the
        # context to the next handler only when its check succeeds.
        self.filename_handler = FilenameValidationHandler()
        self.empty_file_handler = EmptyFileValidationHandler()
        self.encoding_handler = EncodingValidationHandler()
        self.csv_handler = CSVContentValidationHandler()

        self.filename_handler.set_next(self.empty_file_handler)
        self.empty_file_handler.set_next(self.encoding_handler)
        self.encoding_handler.set_next(self.csv_handler)

    EXPECTED_HEADERS = [
        "sensor_id",
        "timestamp",
        "PM2.5",
        "PM10",
        "NO2",
        "O3",
        "CO",
        "temperature",
        "humidity",
        "SO2",
        "NH3",
        "VOC",
    ]

    READING_HEADERS = [
        "PM2.5",
        "PM10",
        "NO2",
        "O3",
        "CO",
        "temperature",
        "humidity",
        "SO2",
        "NH3",
        "VOC",
]

    FILENAME_PATTERN = re.compile(
        r"^AQ_DATA_(\d{14})\.csv$",
        re.IGNORECASE
    )

    NUMBER_PATTERN = re.compile(r"^-?\d+\.\d{3}$")

    MAX_READING = Decimal("9.99")

    # 1. Validate filename
    def validate_filename(self, filename):

        errors = []

        filename_match = self.FILENAME_PATTERN.fullmatch(filename)

        if not filename_match:
            errors.append(
                "Incorrect filename format. Expected "
                "AQ_DATA_YYYYMMDDHHMMSS.csv."
            )

        else:
            try:
                datetime.strptime(
                    filename_match.group(1),
                    "%Y%m%d%H%M%S"
                )

            except ValueError:
                errors.append(
                    "Filename contains an invalid date or time."
                )

        return errors

    # 2. Validate whether the file is empty
    def validate_empty_file(self, file_data):

        if not file_data:
            return ["The file is empty (0 bytes)."]

        return []

    # 3. Validate file encoding
    def validate_encoding(self, file_data):

        try:
            return file_data.decode("utf-8-sig"), []

        except UnicodeDecodeError:
            return None, ["The file is not valid UTF-8 text."]

    # 4. Validate CSV headers
    def validate_headers(self, headers):

        errors = []

        missing = [
            header for header in self.EXPECTED_HEADERS
            if header not in headers
        ]

        unexpected = [
            header for header in headers
            if header not in self.EXPECTED_HEADERS
        ]

        duplicates = sorted({
            header for header in headers
            if headers.count(header) > 1
        })

        if missing:
            errors.append(
                "Missing or incorrectly named headers: "
                + ", ".join(missing)
            )

        if unexpected:
            errors.append(
                "Unexpected or misspelt headers: "
                + ", ".join(unexpected)
            )

        if duplicates:
            errors.append(
                "Duplicate headers: "
                + ", ".join(duplicates)
            )

        if not missing and not unexpected and not duplicates:
            if headers != self.EXPECTED_HEADERS:
                errors.append("CSV headers are in the wrong order.")

        header_positions = (
            {}
            if duplicates
            else {
                header: index
                for index, header in enumerate(headers)
            }
        )

        return errors, header_positions

    # 5. Validate sensor IDs

    def validate_sensor_id(
            self, row, row_number, header_positions, seen_sensor_ids
        ):
    
            errors = []
    
            sensor_index = header_positions.get("sensor_id")
    
            if sensor_index is not None and sensor_index < len(row):
    
                sensor_id = row[sensor_index].strip()
    
                if not sensor_id:
                    errors.append(
                        f"Row {row_number}: sensor_id is missing."
                    )
    
                elif sensor_id in seen_sensor_ids:
                    errors.append(
                        f"Row {row_number}: duplicated sensor_id "
                        f"'{sensor_id}'."
                    )
    
                else:
                    seen_sensor_ids.add(sensor_id)
    
            return errors


    # 6. Validate individual sensor readings
    def validate_reading(self, value, column_name, row_number):

        errors = []

        if not value:
            errors.append(
                f"Row {row_number}: {column_name} is missing."
            )
            return errors

        if not self.NUMBER_PATTERN.fullmatch(value):
            errors.append(
                f"Row {row_number}: {column_name} must be "
                "a number must be 3 decimal places."
            )
            return errors

        try:
            reading = Decimal(value)

        except InvalidOperation:
            errors.append(
                f"Row {row_number}: {column_name} is not numeric."
            )
            return errors

        if not reading.is_finite():
            errors.append(
                f"Row {row_number}: {column_name} must be finite."
            )

        elif reading > self.MAX_READING:
            errors.append(
                f"Row {row_number}: {column_name} exceeds 9.99."
            )

        return errors

    # 7. Validate all sensor readings in one row
    def validate_readings(self, row, row_number, header_positions):

        errors = []

        for column_name in self.READING_HEADERS:

            column_index = header_positions.get(column_name)

            if column_index is None or column_index >= len(row):
                continue

            value = row[column_index].strip()

            errors.extend(
                self.validate_reading(
                    value,
                    column_name,
                    row_number
                )
            )

        return errors

    # 8. Validate CSV data rows
    def validate_rows(self, reader, header_positions):

        errors = []
        seen_sensor_ids = set()
        data_row_count = 0

        for row_number, row in enumerate(reader, start=2):

            data_row_count += 1

            if not row or not any(value.strip() for value in row):
                errors.append(
                    f"Row {row_number}: blank row found."
                )
                continue

            if len(row) != len(self.EXPECTED_HEADERS):
                errors.append(
                    f"Row {row_number}: expected 12 columns, "
                    f"found {len(row)}."
                )

            errors.extend(
                self.validate_sensor_id(
                    row,
                    row_number,
                    header_positions,
                    seen_sensor_ids
                )
            )

            errors.extend(
                self.validate_readings(
                    row,
                    row_number,
                    header_positions
                )
            )

        if data_row_count == 0:
            errors.append(
                "The CSV contains headers but no data rows."
            )

        return errors

    # 9. Run the content-validation part of the chain.
    def validate_file_content(self, file_data):
        context = ValidationContext("", file_data)
        return self.empty_file_handler.handle(context, self)

    # 10. Start the complete validation chain.
    def validate(self, filename, file_data):
        context = ValidationContext(filename, file_data)
        return self.filename_handler.handle(context, self)


# ======================================================
# MAIN APPLICATION
# ======================================================

class GEADataProcessor:

    def __init__(self, root, ftp_connection=None):

        self.root = root

        self.ftp_connection = ftp_connection or FTPConnection()
        self.validator = DataValidation()


        self.root.title(
            "GEA Data Processor - Secure File Management"
        )

        self.root.geometry("1400x850")
        self.root.minsize(1100, 700)

        self.colors = {
            "navy": "#24364B",
            "navy_light": "#344B63",
            "blue": "#3984C6",
            "blue_light": "#E8F2FC",
            "background": "#F2F5F9",
            "white": "#FFFFFF",
            "border": "#DCE3EB",
            "text": "#26374A",
            "muted": "#8491A0",
            "green": "#25845B",
            "green_light": "#E7F5ED",
            "red": "#D34F50",
            "red_light": "#FCEBEC",
            "orange": "#C58A32",
            "orange_light": "#FFF5E5",
        }

        self.connected = False
        self.all_files = []
        self.tested_file_status = {}

        self.log_categories = [
            "Activity",
            "Valid",
            "Invalid"
        ]

        self.log_widgets = {}

        # Error logs are created only when an actual error is recorded.
        # Errors from one validation run are grouped into the same text file.
        self.current_validation_log_file = None
        self.validation_log_active = False
        self.processing_active = False
        self.validation_results = {}

        self.connection_status = tk.StringVar(
            value="Disconnected"
        )

        self.file_count = tk.StringVar(
            value="0 files"
        )

        self.selected_file = tk.StringVar(
            value="No file selected"
        )

        self.footer_message = tk.StringVar(
            value="Ready | Waiting for connection"
        )

        self.setup_window()
        self.setup_styles()
        self.create_interface()
        self.load_tested_file_status()
        self.clean_error_log_directory()

    # ==================================================
    # WINDOW CONFIGURATION
    # ==================================================

    def setup_window(self):

        self.root.configure(
            bg=self.colors["background"]
        )

        self.root.grid_rowconfigure(3, weight=1)
        self.root.grid_columnconfigure(0, weight=1)

    def setup_styles(self):

        style = ttk.Style()
        style.theme_use("clam")

        style.configure(
            "Treeview",
            background=self.colors["white"],
            foreground=self.colors["text"],
            fieldbackground=self.colors["white"],
            rowheight=35,
            font=("Segoe UI", 10),
            borderwidth=0
        )

        style.configure(
            "Treeview.Heading",
            background="#EAF0F6",
            foreground=self.colors["text"],
            font=("Segoe UI", 9, "bold"),
            padding=10,
            relief="flat"
        )

        style.map(
            "Treeview",
            background=[("selected", "#DCEBFA")],
            foreground=[("selected", self.colors["text"])]
        )

        style.configure(
            "TNotebook",
            background=self.colors["white"],
            borderwidth=0
        )

        style.configure(
            "TNotebook.Tab",
            background="#EAF0F6",
            foreground=self.colors["text"],
            padding=(15, 9),
            font=("Segoe UI", 9, "bold")
        )

        style.map(
            "TNotebook.Tab",
            background=[("selected", self.colors["white"])],
            foreground=[("selected", self.colors["blue"])]
        )

    # ==================================================
    # MAIN INTERFACE
    # ==================================================

    def create_interface(self):

        self.create_header()
        self.create_connection_panel()
        self.create_directory_panel()
        self.create_workspace()
        self.create_footer()

    # ==================================================
    # HEADER
    # ==================================================

    def create_header(self):

        header = tk.Frame(
            self.root,
            bg=self.colors["navy"],
            height=70
        )

        header.grid(row=0, column=0, sticky="ew")
        header.grid_propagate(False)

        title_frame = tk.Frame(
            header,
            bg=self.colors["navy"]
        )

        title_frame.pack(
            side="left",
            padx=22,
            pady=12
        )

        tk.Label(
            title_frame,
            text="▣",
            font=("Segoe UI", 23),
            fg="#8CC5F4",
            bg=self.colors["navy"]
        ).pack(side="left", padx=(0, 12))

        tk.Label(
            title_frame,
            text="Automated Air Quality Data Ingestion and Validation System",
            font=("Segoe UI", 18, "bold"),
            fg=self.colors["white"],
            bg=self.colors["navy"]
        ).pack(side="left")

        status_frame = tk.Frame(
            header,
            bg=self.colors["navy"]
        )

        status_frame.pack(side="right", padx=25)

        self.header_indicator = tk.Label(
            status_frame,
            text="●",
            fg=self.colors["red"],
            bg=self.colors["navy"],
            font=("Segoe UI", 12)
        )

        self.header_indicator.pack(side="left", padx=5)

        tk.Label(
            status_frame,
            textvariable=self.connection_status,
            font=("Segoe UI", 10, "bold"),
            fg=self.colors["white"],
            bg=self.colors["navy"]
        ).pack(side="left")

    # ==================================================
    # SERVER CONNECTION
    # ==================================================

    def create_connection_panel(self):

        panel = self.create_section(
            self.root,
            "SERVER CONNECTION"
        )

        panel.grid(
            row=1,
            column=0,
            sticky="ew",
            padx=16,
            pady=(12, 8)
        )

        content = tk.Frame(
            panel,
            bg=self.colors["white"]
        )

        content.pack(
            fill="x",
            padx=14,
            pady=12
        )

        self.connection_entries = {}

        fields = [
            ("FTP Host", 25),
            ("Username", 20),
            ("Password", 20)
        ]

        for index, (name, width) in enumerate(fields):

            field = tk.Frame(
                content,
                bg=self.colors["white"]
            )

            field.grid(
                row=0,
                column=index,
                padx=(0, 20),
                sticky="w"
            )

            tk.Label(
                field,
                text=name,
                font=("Segoe UI", 9, "bold"),
                fg=self.colors["muted"],
                bg=self.colors["white"]
            ).pack(anchor="w", pady=(0, 5))

            entry = ttk.Entry(
                field,
                width=width,
                font=("Segoe UI", 10)
            )

            entry.pack(ipady=5)

            self.connection_entries[name] = entry

        self.connection_entries["FTP Host"].insert(
            0,
            "127.0.0.1"
        )

        self.connection_entries["Password"].configure(
            show="*"
        )

        button_frame = tk.Frame(
            content,
            bg=self.colors["white"]
        )

        button_frame.grid(
            row=0,
            column=3,
            padx=5,
            sticky="s"
        )

        self.create_button(
            button_frame,
            "Connect",
            self.on_connect,
            "primary"
        ).pack(side="left", padx=4)

        self.create_button(
            button_frame,
            "Disconnect",
            self.on_disconnect,
            "secondary"
        ).pack(side="left", padx=4)

        tk.Label(
            content,
            textvariable=self.file_count,
            font=("Segoe UI", 10, "bold"),
            fg=self.colors["muted"],
            bg=self.colors["white"]
        ).grid(
            row=0,
            column=4,
            padx=15,
            sticky="e"
        )

        content.columnconfigure(4, weight=1)

    # ==================================================
    # WORKSPACE DIRECTORIES
    # ==================================================

    def create_directory_panel(self):

        panel = self.create_section(
            self.root,
            "WORKSPACE DIRECTORIES"
        )

        panel.grid(
            row=2,
            column=0,
            sticky="ew",
            padx=16,
            pady=(0, 10)
        )

        content = tk.Frame(
            panel,
            bg=self.colors["white"]
        )

        content.pack(
            fill="x",
            padx=12,
            pady=10
        )

        self.directory_entries = {}

        directories = [
            "Download Directory",
            "Archive Directory",
            "Error Directory"
        ]

        for index, name in enumerate(directories):

            field = tk.Frame(
                content,
                bg=self.colors["white"]
            )

            field.grid(
                row=0,
                column=index,
                padx=7,
                sticky="ew"
            )

            tk.Label(
                field,
                text=name,
                font=("Segoe UI", 9),
                fg=self.colors["muted"],
                bg=self.colors["white"]
            ).pack(anchor="w", pady=(0, 5))

            row = tk.Frame(
                field,
                bg=self.colors["white"]
            )

            row.pack(fill="x")

            entry = ttk.Entry(
                row,
                font=("Segoe UI", 9)
            )

            entry.pack(
                side="left",
                fill="x",
                expand=True,
                ipady=4
            )

            self.directory_entries[name] = entry

            default_folders = {
                "Download Directory": "Downloads",
                "Archive Directory": "Archive",
                "Error Directory": "Error",
            }

            if name in default_folders:
                default_directory = os.path.join(
                    os.path.dirname(os.path.abspath(__file__)),
                    default_folders[name]
                )
                entry.insert(0, default_directory)

            self.create_button(
                row,
                "Browse",
                lambda key=name: self.browse_directory(key),
                "secondary"
            ).pack(side="left", padx=(5, 0))

            content.columnconfigure(index, weight=1)

    def browse_directory(self, name):

        directory = filedialog.askdirectory(
            title=f"Select {name}"
        )

        if directory:

            entry = self.directory_entries[name]

            entry.delete(0, tk.END)
            entry.insert(0, directory)

            if name == "Error Directory":
                self.tested_file_status.clear()
                self.load_tested_file_status()
                self.display_files(self.all_files)

            self.log_activity(
                f"{name} updated.",
                "Activity",
                "normal"
            )

    # ==================================================
    # MAIN WORKSPACE
    # ==================================================

    def create_workspace(self):

        workspace = tk.Frame(
            self.root,
            bg=self.colors["background"]
        )

        workspace.grid(
            row=3,
            column=0,
            sticky="nsew",
            padx=16,
            pady=(0, 12)
        )

        workspace.grid_rowconfigure(0, weight=1)
        workspace.grid_columnconfigure(0, weight=6)
        workspace.grid_columnconfigure(1, weight=4)

        self.create_file_browser(workspace)
        self.create_activity_monitor(workspace)

    # ==================================================
    # FILE BROWSER
    # ==================================================

    def create_file_browser(self, parent):

        panel = self.create_section(
            parent,
            "SERVER FILE BROWSER"
        )

        panel.grid(
            row=0,
            column=0,
            sticky="nsew",
            padx=(0, 8)
        )

        panel.grid_rowconfigure(2, weight=1)
        panel.grid_columnconfigure(0, weight=1)

        # File browser heading

        heading = tk.Frame(
            panel,
            bg=self.colors["white"]
        )

        heading.grid(
            row=0,
            column=0,
            sticky="ew",
            padx=14,
            pady=(12, 5)
        )

        tk.Label(
            heading,
            text="Available Server Files",
            font=("Segoe UI", 12, "bold"),
            fg=self.colors["text"],
            bg=self.colors["white"]
        ).pack(side="left")

        self.file_status = tk.Label(
            heading,
            text="Live server listing",
            font=("Segoe UI", 9),
            fg=self.colors["muted"],
            bg=self.colors["white"]
        )

        self.file_status.pack(side="right")

        # Search section

        search_frame = tk.Frame(
            panel,
            bg=self.colors["white"]
        )

        search_frame.grid(
            row=1,
            column=0,
            sticky="ew",
            padx=14,
            pady=10
        )

        tk.Label(
            search_frame,
            text="⌕  Search File",
            font=("Segoe UI", 9, "bold"),
            fg=self.colors["text"],
            bg=self.colors["white"]
        ).pack(side="left", padx=(0, 10))

        self.search_entry = ttk.Entry(
            search_frame,
            font=("Segoe UI", 10)
        )

        self.search_entry.pack(
            side="left",
            fill="x",
            expand=True,
            ipady=5
        )

        # Search by clicking the button or pressing Enter.

        self.search_button = self.create_button(
            search_frame,
            "Search",
            self.on_search,
            "primary"
        )

        self.search_button.pack(side="left", padx=(7, 0))

        self.search_entry.bind(
            "<Return>",
            lambda event: self.search_button.invoke()
        )

        # Clear button
        self.create_button(
            search_frame,
            "Clear",
            self.clear_search,
            "secondary"
        ).pack(side="left", padx=(7, 0))

        # File table

        table_frame = tk.Frame(
            panel,
            bg=self.colors["white"]
        )

        table_frame.grid(
            row=2,
            column=0,
            sticky="nsew",
            padx=14,
            pady=(0, 10)
        )

        table_frame.grid_rowconfigure(0, weight=1)
        table_frame.grid_columnconfigure(0, weight=1)

        columns = (
            "filename",
            "type",
            "size",
            "modified",
            "status"
        )

        self.file_tree = ttk.Treeview(
            table_frame,
            columns=columns,
            show="headings",
            selectmode="browse"
        )

        column_settings = {
            "filename": ("FILE NAME", 230),
            "type": ("TYPE", 70),
            "size": ("SIZE", 75),
            "modified": ("LAST MODIFIED", 120),
            "status": ("STATUS", 90)
        }

        for column, (heading, width) in column_settings.items():

            self.file_tree.heading(
                column,
                text=heading
            )

            self.file_tree.column(
                column,
                width=width,
                minwidth=60,
                anchor="w"
            )

        scrollbar = ttk.Scrollbar(
            table_frame,
            orient="vertical",
            command=self.file_tree.yview
        )

        self.file_tree.configure(
            yscrollcommand=scrollbar.set
        )

        self.file_tree.grid(
            row=0,
            column=0,
            sticky="nsew"
        )

        scrollbar.grid(
            row=0,
            column=1,
            sticky="ns"
        )

        self.file_tree.bind(
            "<<TreeviewSelect>>",
            self.on_file_select
        )

        # Selected file information

        selected_frame = tk.Frame(
            panel,
            bg="#F0F5FA"
        )

        selected_frame.grid(
            row=3,
            column=0,
            sticky="ew",
            padx=14,
            pady=(0, 10)
        )

        tk.Label(
            selected_frame,
            text="SELECTED FILE",
            font=("Segoe UI", 8, "bold"),
            fg=self.colors["muted"],
            bg="#F0F5FA"
        ).pack(
            anchor="w",
            padx=10,
            pady=(7, 2)
        )

        tk.Label(
            selected_frame,
            textvariable=self.selected_file,
            font=("Segoe UI", 9),
            fg=self.colors["text"],
            bg="#F0F5FA"
        ).pack(
            anchor="w",
            padx=10,
            pady=(0, 7)
        )

        # Main action buttons

        action_frame = tk.Frame(
            panel,
            bg=self.colors["white"]
        )

        action_frame.grid(
            row=4,
            column=0,
            sticky="ew",
            padx=11,
            pady=(0, 12)
        )

        actions = [
            ("Validate", self.on_validate, "primary"),
            ("Process", self.on_process, "primary"),
            ("Download", self.on_download, "secondary"),
            ("Refresh", self.on_refresh, "secondary"),
            ("Statistics", self.on_statistics, "secondary")
        ]

        for text, command, style in actions:

            self.create_button(
                action_frame,
                text,
                command,
                style
            ).pack(
                side="left",
                fill="x",
                expand=True,
                padx=3
            )

    # ==================================================
    # ACTIVITY MONITOR
    # ==================================================

    def create_activity_monitor(self, parent):

        panel = self.create_section(
            parent,
            "ACTIVITY MONITOR"
        )

        panel.grid(
            row=0,
            column=1,
            sticky="nsew",
            padx=(8, 0)
        )

        panel.grid_rowconfigure(1, weight=1)
        panel.grid_columnconfigure(0, weight=1)

        heading = tk.Frame(
            panel,
            bg=self.colors["white"]
        )

        heading.grid(
            row=0,
            column=0,
            sticky="ew",
            padx=13,
            pady=(12, 8)
        )

        tk.Label(
            heading,
            text="Processing Logs",
            font=("Segoe UI", 12, "bold"),
            fg=self.colors["text"],
            bg=self.colors["white"]
        ).pack(side="left")

        tk.Label(
            heading,
            text="● LIVE MONITOR",
            font=("Segoe UI", 8, "bold"),
            fg=self.colors["green"],
            bg=self.colors["green_light"],
            padx=7,
            pady=4
        ).pack(side="right")

        self.notebook = ttk.Notebook(panel)

        self.notebook.grid(
            row=1,
            column=0,
            sticky="nsew",
            padx=12,
            pady=(0, 10)
        )

        for category in self.log_categories:
            self.create_log_tab(category)

        # Activity log controls

        control_frame = tk.Frame(
            panel,
            bg=self.colors["white"]
        )

        control_frame.grid(
            row=2,
            column=0,
            sticky="ew",
            padx=12,
            pady=(0, 12)
        )

        self.create_button(
            control_frame,
            "Open Error Logs",
            self.open_error_log,
            "primary"
        ).pack(side="left", padx=3)

        self.create_button(
            control_frame,
            "Clear Activity Logs",
            self.clear_logs,
            "secondary"
        ).pack(side="right", padx=3)

        self.create_button(
            control_frame,
            "Help",
            self.show_help,
            "secondary"
        ).pack(side="right", padx=3)

    def create_log_tab(self, category):

        tab = tk.Frame(
            self.notebook,
            bg=self.colors["white"]
        )

        self.notebook.add(
            tab,
            text=category
        )

        tab.grid_rowconfigure(0, weight=1)
        tab.grid_columnconfigure(0, weight=1)

        text_area = tk.Text(
            tab,
            wrap="word",
            font=("Consolas", 9),
            bg="#FFFFFF",
            fg=self.colors["text"],
            padx=12,
            pady=12,
            relief="flat",
            state="disabled"
        )

        scrollbar = ttk.Scrollbar(
            tab,
            orient="vertical",
            command=text_area.yview
        )

        text_area.configure(
            yscrollcommand=scrollbar.set
        )

        text_area.grid(
            row=0,
            column=0,
            sticky="nsew"
        )

        scrollbar.grid(
            row=0,
            column=1,
            sticky="ns"
        )

        text_area.tag_configure(
            "success",
            foreground=self.colors["green"]
        )

        text_area.tag_configure(
            "error",
            foreground=self.colors["red"]
        )

        text_area.tag_configure(
            "warning",
            foreground=self.colors["orange"]
        )

        text_area.tag_configure(
            "normal",
            foreground=self.colors["text"]
        )

        self.log_widgets[category] = text_area

    # ==================================================
    # FOOTER
    # ==================================================

    def create_footer(self):

        footer = tk.Frame(
            self.root,
            bg="#E6EBF1",
            height=40
        )

        footer.grid(
            row=4,
            column=0,
            sticky="ew"
        )

        footer.grid_propagate(False)

        tk.Label(
            footer,
            textvariable=self.footer_message,
            font=("Segoe UI", 9),
            fg=self.colors["text"],
            bg="#E6EBF1"
        ).pack(
            side="left",
            padx=18,
            pady=10
        )

    # ==================================================
    # REUSABLE UI COMPONENTS
    # ==================================================

    def create_section(self, parent, title):

        return tk.LabelFrame(
            parent,
            text=f"  {title}  ",
            font=("Segoe UI", 9, "bold"),
            fg=self.colors["text"],
            bg=self.colors["white"],
            bd=1,
            relief="solid",
            highlightbackground=self.colors["border"]
        )

    def create_button(
        self,
        parent,
        text,
        command,
        style="secondary"
    ):

        if style == "primary":
            background = self.colors["blue"]
            foreground = self.colors["white"]

        else:
            background = "#EAF0F6"
            foreground = self.colors["text"]

        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=background,
            fg=foreground,
            activebackground=self.colors["navy_light"],
            activeforeground=self.colors["white"],
            font=("Segoe UI", 9, "bold"),
            relief="flat",
            bd=0,
            padx=11,
            pady=8,
            cursor="hand2"
        )

    def display_files(self, files):

        for item in self.file_tree.get_children():
            self.file_tree.delete(item)

        for file_data in files:

            display_data = list(file_data)
            filename = display_data[0]

            if len(display_data) > 4:
                display_data[4] = self.tested_file_status.get(
                    filename,
                    display_data[4]
                )

            self.file_tree.insert(
                "",
                tk.END,
                values=display_data
            )

        self.file_count.set(
            f"{len(files)} files"
        )

        self.file_status.configure(
            text=f"{len(files)} files displayed"
        )

    # ==================================================
    # SEARCH AND FILE SELECTION
    # ==================================================

    def on_search(self):
        """Search server files when the Search button is clicked."""

        keyword = self.search_entry.get().strip().lower()

        # Check whether the search field is empty.

        if not keyword:

            messagebox.showwarning(
                "Search Required",
                "Please enter a filename or keyword to search."
            )

            self.log_activity(
                "Search cancelled: no search keyword entered.",
                "Activity",
                "warning"
            )

            return

        # Check FTP connection.

        if not self.ftp_connection.is_connected():

            self.connected = False
            self.connection_status.set("Disconnected")

            self.header_indicator.configure(
                fg=self.colors["red"]
            )

            messagebox.showwarning(
                "Not Connected",
                "Please connect to the FTP server before searching."
            )

            self.log_activity(
                "Search failed: no active FTP connection.",
                "Activity",
                "warning"
            )

            return

        # Check whether any files are available.

        if not self.all_files:

            messagebox.showinfo(
                "No Files Available",
                "There are currently no files available on the server."
            )

            self.log_activity(
                "Search completed: no server files available.",
                "Activity",
                "warning"
            )

            return

        # Find matching filenames.

        matching_files = [
            file_data
            for file_data in self.all_files
            if keyword in file_data[0].lower()
        ]

        self.display_files(matching_files)

        self.selected_file.set("No file selected")

        # Show search result.

        if not matching_files:

            messagebox.showwarning(
                "File Not Found",
                f"No files matching '{keyword}' were found."
            )

            self.log_activity(
                f"Search failed: no files found matching '{keyword}'.",
                "Activity",
                "warning"
            )

        else:

            messagebox.showinfo(
                "Search Successful",
                f"Found {len(matching_files)} matching file(s)."
            )

            self.log_activity(
                f"Search successful: found {len(matching_files)} "
                f"file(s) matching '{keyword}'.",
                "Activity",
                "success"
            )

    def clear_search(self):

        self.search_entry.delete(0, tk.END)

        self.display_files(self.all_files)

        self.selected_file.set("No file selected")

        self.log_activity(
            "File search cleared.",
            "Activity",
            "normal"
        )

    def on_file_select(self, event=None):

        selected = self.file_tree.selection()

        if not selected:
            return

        values = self.file_tree.item(
            selected[0],
            "values"
        )

        self.selected_file.set(values[0])

        self.footer_message.set(
            f"Selected file: {values[0]}"
        )

    def get_selected_filename(self):

        selected = self.file_tree.selection()

        if not selected:

            messagebox.showwarning(
                "No File Selected",
                "Please select a file first."
            )

            return None

        values = self.file_tree.item(
            selected[0],
            "values"
        )

        return values[0]

    # ==================================================
    # ACTIVITY LOGGING
    # ==================================================

    def get_directory_path(self, directory_name, default_folder):
        """Return a configured directory, creating its default when needed."""

        directory = self.directory_entries[directory_name].get().strip()

        if not directory:
            directory = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                default_folder
            )
            entry = self.directory_entries[directory_name]
            entry.delete(0, tk.END)
            entry.insert(0, directory)

        os.makedirs(directory, exist_ok=True)
        return directory

    def get_error_log_directory(self):
        """Return the separate folder used for UUID v1 text audit logs."""

        log_directory = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "Error Logs"
        )
        os.makedirs(log_directory, exist_ok=True)
        return log_directory

    def clean_error_log_directory(self):
        """Remove non-error entries from older logs and delete empty log files."""

        log_directory = self.get_error_log_directory()

        try:
            log_filenames = os.listdir(log_directory)
        except OSError as error:
            print(f"Could not inspect Error Logs folder: {error}")
            return

        for log_filename in log_filenames:
            if not (
                log_filename.startswith("error_log_")
                and log_filename.endswith(".txt")
            ):
                continue

            log_path = os.path.join(log_directory, log_filename)

            try:
                with open(log_path, "r", encoding="utf-8") as log_file:
                    original_lines = log_file.readlines()

                error_lines = []
                for line in original_lines:
                    category_match = re.search(r"\]\s*\[([^]]+)\]", line)
                    if not category_match:
                        continue

                    category = category_match.group(1).strip().upper()
                    if (
                        "ERROR" in category
                        or category in {"INVALID", "EXCEPTION", "CRITICAL"}
                    ):
                        error_lines.append(line)

                if error_lines:
                    if error_lines != original_lines:
                        with open(log_path, "w", encoding="utf-8") as log_file:
                            log_file.writelines(error_lines)
                else:
                    os.remove(log_path)

            except (OSError, UnicodeDecodeError) as error:
                print(f"Could not clean old error log {log_filename}: {error}")

    def get_tested_status_file(self):
        """Return the JSON file used to persist tested-file statuses."""

        return os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "tested_file_status.json"
        )

    def generate_uuid(self):
        """Request a UUID v1 from the external API, with a local v1 fallback."""

        api_url = "https://www.uuidtools.com/api/generate/v1"

        try:
            response = requests.get(api_url, timeout=5)

            response.raise_for_status()
            payload = response.json()

            if isinstance(payload, list) and payload:
                candidate = str(payload[0])
            elif isinstance(payload, str):
                candidate = payload
            else:
                raise ValueError("UUID API returned an unexpected response")

            generated_uuid = uuid_module.UUID(candidate)

            if generated_uuid.version != 1:
                raise ValueError("UUID API did not return a version 1 UUID")

            return str(generated_uuid)

        except (requests.RequestException, ValueError, TypeError) as error:
            print(
                f"UUID v1 API unavailable ({error}); "
                "using Python's local UUID v1 generator instead."
            )
            return str(uuid_module.uuid1())
        
    def create_error_log_file(self):
        """Create one uniquely named UUID v1 text log for a validation run."""

        error_directory = self.get_error_log_directory()

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        unique_id = self.generate_uuid()
        filename = f"error_log_{timestamp}_{unique_id}.txt"

        return os.path.join(error_directory, filename)

    def append_to_current_log(self, message, category="ERROR"):
        """Write one actual error message to the current error log."""

        if not self.current_validation_log_file:
            self.current_validation_log_file = self.create_error_log_file()

        timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        with open(
            self.current_validation_log_file,
            "a",
            encoding="utf-8"
        ) as log_file:
            log_file.write(
                f"[{timestamp}] [{category.upper()}] {message}\n"
            )

    def save_validation_result(self, filename, status):
        """Persist tested-file status separately from error text logs."""

        status_path = self.get_tested_status_file()
        temporary_path = status_path + ".tmp"

        try:
            with open(temporary_path, "w", encoding="utf-8") as status_file:
                json.dump(
                    self.tested_file_status,
                    status_file,
                    indent=4,
                    sort_keys=True
                )

            os.replace(temporary_path, status_path)

        except (OSError, TypeError, ValueError) as error:
            message = (
                f"Could not save tested-file status for '{filename}': {error}"
            )
            self.log_activity(message, "Activity", "error")

        finally:
            self.current_validation_log_file = None

    def load_tested_file_status(self):
        """Load tested statuses from JSON, migrating older log records once."""

        status_path = self.get_tested_status_file()

        if os.path.isfile(status_path):
            try:
                with open(status_path, "r", encoding="utf-8") as status_file:
                    saved_statuses = json.load(status_file)

                if isinstance(saved_statuses, dict):
                    self.tested_file_status = {
                        str(filename): status
                        for filename, status in saved_statuses.items()
                        if status in ("Valid", "Invalid")
                    }
                return

            except (OSError, json.JSONDecodeError) as error:
                print(f"Could not load tested-file statuses: {error}")

        # One-time compatibility migration for logs created by older versions.
        # New error logs never store validation-start or validation-result entries.
        legacy_directories = [self.get_error_log_directory()]

        try:
            legacy_directory = self.get_directory_path(
                "Error Directory",
                "Error"
            )
            if os.path.abspath(legacy_directory) not in {
                os.path.abspath(path) for path in legacy_directories
            }:
                legacy_directories.append(legacy_directory)
        except OSError as error:
            print(f"Could not access the previous log directory: {error}")

        for log_directory in legacy_directories:
            try:
                filenames = os.listdir(log_directory)
            except OSError as error:
                print(f"Could not list {log_directory}: {error}")
                continue

            for log_filename in filenames:
                if not (
                    log_filename.startswith("error_log_")
                    and log_filename.endswith(".txt")
                ):
                    continue

                log_path = os.path.join(log_directory, log_filename)

                try:
                    with open(log_path, "r", encoding="utf-8") as log_file:
                        for line in log_file:
                            marker = "[VALIDATION RESULT] "
                            if marker not in line:
                                continue

                            record = line.split(marker, 1)[1].strip()
                            try:
                                filename, status = record.rsplit(": ", 1)
                            except ValueError:
                                continue

                            if status in ("Valid", "Invalid"):
                                self.tested_file_status[filename] = status

                except (OSError, UnicodeDecodeError) as error:
                    print(f"Could not read {log_filename}: {error}")

        if self.tested_file_status:
            self.save_validation_result("legacy migration", "")

    def save_error_log(self, message, category="ERROR"):
        """Write an actual error, grouping messages only during validation."""

        validation_is_active = self.validation_log_active

        try:
            self.append_to_current_log(message, category)
        except OSError as error:
            print(f"Could not write to error log: {error}")
        finally:
            # Outside validation, each independent error gets its own file.
            if not validation_is_active:
               self.current_validation_log_file = None
 
    def log_activity(
        self,
        message,
        category="Activity",
        level="normal"
    ):
        """Display application activity in the GUI only."""

        timestamp = datetime.now().strftime("%H:%M:%S")

        if category not in self.log_widgets:
            category = "Activity"

        text_area = self.log_widgets[category]
        text_area.configure(state="normal")
        text_area.insert(
            tk.END,
            f"[{timestamp}] {message}\n",
            level
        )
        text_area.see(tk.END)
        text_area.configure(state="disabled")

        # File output is deferred until the user clicks Process.
        # Validate displays errors in the GUI but does not create text logs.
        # Process writes genuine errors to the Error Logs folder.
        if level == "error" and self.processing_active:
            self.save_error_log(message, f"{category.upper()} ERROR")

        self.footer_message.set(message)

    def update_file_status(self, filename, status):
        """Record a file's validation status in the list and file table."""

        self.tested_file_status[filename] = status

        updated_files = []

        for file_data in self.all_files:
            values = list(file_data)

            if values[0] == filename and len(values) > 4:
                values[4] = status

            updated_files.append(tuple(values))

        self.all_files = updated_files

        for item in self.file_tree.get_children():
            values = list(self.file_tree.item(item, "values"))

            if values and values[0] == filename and len(values) > 4:
                values[4] = status
                self.file_tree.item(item, values=values)

    def save_valid_file(self, filename, file_data):
        """Save a successfully validated remote file in Archive Directory."""

        try:
            archive_directory = self.get_directory_path(
                "Archive Directory",
                "Archive"
            )

            destination_path = os.path.join(archive_directory, filename)

            # Avoid overwriting an existing archived file.
            if os.path.exists(destination_path):
                name, extension = os.path.splitext(filename)
                copy_number = 1

                while os.path.exists(destination_path):
                    destination_path = os.path.join(
                        archive_directory,
                        f"{name}_{copy_number}{extension}"
                    )
                    copy_number += 1

            with open(destination_path, "wb") as output_file:
                output_file.write(file_data)

            return destination_path

        except OSError as error:
            message = f"Could not archive valid file '{filename}': {error}"
            self.log_activity(message, "Activity", "error")
            return None

    def open_error_log(self):
        """Open the Error Logs folder in the operating system's file manager."""

        self.clean_error_log_directory()
        log_directory = self.get_error_log_directory()

        try:
            log_directory = os.path.normpath(os.path.abspath(log_directory))

            if sys.platform.startswith("win"):
                os.startfile(log_directory)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", log_directory])
            else:
                subprocess.Popen(["xdg-open", log_directory])

            # This confirmation appears in the GUI only, not in an error file.
            self.log_activity(
                f"Opened Error Logs folder: {log_directory}",
                "Activity",
                "normal"
            )

        except (OSError, subprocess.SubprocessError, AttributeError) as error:
            messagebox.showerror(
                "Unable to Open Error Logs Folder",
                f"Could not open the folder.\n\n{error}\n\n"
                f"Saved location: {log_directory}"
            )

    def save_invalid_file(self, filename, file_data):
        """Save the original rejected file in Error Directory."""

        try:
            error_directory = self.get_directory_path(
                "Error Directory",
                "Error"
            )

            destination_path = os.path.join(error_directory, filename)

            # Preserve any existing file instead of overwriting it.
            if os.path.exists(destination_path):
                name, extension = os.path.splitext(filename)
                copy_number = 1

                while os.path.exists(destination_path):
                    destination_path = os.path.join(
                        error_directory,
                        f"{name}_{copy_number}{extension}"
                    )
                    copy_number += 1

            with open(destination_path, "wb") as output_file:
                output_file.write(file_data)

            return destination_path

        except OSError as error:
            message = f"Could not save invalid file '{filename}': {error}"
            self.log_activity(message, "Activity", "error")
            return None


    def save_downloaded_file(self, filename, file_data):
        """Save a downloaded server file in the configured Download Directory."""

        download_directory = self.get_directory_path(
            "Download Directory",
            "Downloads"
        )

        # Use only the filename so a remote path cannot create local folders.
        local_filename = os.path.basename(filename.replace("\\", "/"))
        if not local_filename or local_filename in (".", ".."):
            raise ValueError("The selected server filename is not valid.")

        destination_path = os.path.join(download_directory, local_filename)

        # Keep existing downloads and add a number to the new copy.
        if os.path.exists(destination_path):
            name, extension = os.path.splitext(local_filename)
            copy_number = 1

            while os.path.exists(destination_path):
                destination_path = os.path.join(
                    download_directory,
                    f"{name}_{copy_number}{extension}"
                )
                copy_number += 1

        with open(destination_path, "wb") as output_file:
            output_file.write(file_data)

        return destination_path

    def clear_logs(self):

        confirm = messagebox.askyesno(
            "Clear Activity Logs",
            "Are you sure you want to clear all activity logs?"
        )

        if not confirm:
            return

        for text_area in self.log_widgets.values():

            text_area.configure(state="normal")
            text_area.delete("1.0", tk.END)
            text_area.configure(state="disabled")

        self.footer_message.set(
            "All activity logs cleared."
        )

        messagebox.showinfo(
            "Logs Cleared",
            "All activity logs have been cleared successfully."
        )

    # ==================================================
    # CONNECTION BUTTONS
    # ==================================================

    def on_connect(self):

        host = self.connection_entries["FTP Host"].get().strip()
        username = self.connection_entries["Username"].get().strip()
        password = self.connection_entries["Password"].get()

        if not host or not username or not password:

            messagebox.showwarning(
                "Missing Information",
                "Please enter the host, username and password."
            )

            self.log_activity(
                "Connection request rejected: missing information.",
                "Activity",
                "warning"
            )

            return

        try:

            self.ftp_connection.connect(
                host,
                username,
                password
            )

            self.connected = True
            self.connection_status.set("Connected")

            self.header_indicator.configure(
                fg=self.colors["green"]
            )

            self.log_activity(
                f"Successfully connected to {host}.",
                "Valid",
                "success"
            )

            self.on_refresh()

            messagebox.showinfo(
                "Connection Successful",
                f"Connected to FTP server: {host}"
            )

        except ftplib.all_errors as error:

            self.connected = False
            self.connection_status.set("Connection Failed")

            self.header_indicator.configure(
                fg=self.colors["red"]
            )

            self.log_activity(
                f"FTP connection failed: {error}",
                "Activity",
                "error"
            )

            messagebox.showerror(
                "FTP Connection Error",
                str(error)
            )

    def on_disconnect(self):

        was_connected = self.ftp_connection.is_connected()

        self.ftp_connection.disconnect()

        self.connected = False
        self.connection_status.set("Disconnected")

        self.header_indicator.configure(
            fg=self.colors["red"]
        )

        self.all_files.clear()

        self.display_files([])

        self.selected_file.set("No file selected")

        if was_connected:

            messagebox.showinfo(
                "Disconnected",
                "Successfully disconnected from the FTP server."
            )

            self.log_activity(
                "Disconnected from FTP server.",
                "Activity",
                "success"
            )

        else:

            messagebox.showwarning(
                "Already Disconnected",
                "There is no active FTP connection."
            )

            self.log_activity(
                "Disconnect requested while already disconnected.",
                "Activity",
                "warning"
            )

    # ==================================================
    # FILE ACTION BUTTONS
    # ==================================================

    def on_validate(self):
        """Validate the selected file without saving it to any folder."""

        filename = self.get_selected_filename()

        if not filename:
            self.log_activity(
                "Validation cancelled: no file selected.",
                "Activity",
                "warning"
            )
            return

        # Prevent repeated validation during the same tested-file lifecycle.
        if filename in self.tested_file_status:
            status = self.tested_file_status[filename]

            messagebox.showwarning(
                "File Already Tested",
                f"'{filename}' has already been tested.\n"
                f"Its validation status is: {status}."
            )

            self.log_activity(
                f"Validation blocked: {filename} has already been tested.",
                "Activity",
                "warning"
            )
            return

        try:
            file_data = self.ftp_connection.read_file(filename)
        except Exception as error:
            self.log_activity(
                f"{filename}: Unable to read file: {error}",
                "Invalid",
                "error"
            )
            return

        try:
            errors = self.validator.validate(filename, file_data)
        except Exception as error:
            self.log_activity(
                f"{filename}: Unexpected validation error: {error}",
                "Invalid",
                "error"
            )
            return

        status = "Invalid" if errors else "Valid"

        # Keep the exact validated bytes and results for the Process button.
        # Nothing is written to Archive, Error, or Error Logs at this stage.
        self.validation_results[filename] = {
            "file_data": file_data,
            "errors": list(errors),
            "status": status,
        }

        if errors:
            for validation_error in errors:
                self.log_activity(
                    f"{filename}: {validation_error}",
                    "Invalid",
                    "error"
                )

            self.log_activity(
                f"{filename}: Validation failed. Click Process to save the "
                "rejected file and its error log.",
                "Invalid",
                "warning"
            )
        else:
            self.log_activity(
                f"{filename}: Validation passed. Click Process to archive "
                "the file.",
                "Valid",
                "success"
            )

        # Persist the tested status separately from all output files.
        self.update_file_status(filename, status)
        self.save_validation_result(filename, status)

    def on_process(self):
        """Save a previously validated file after the user clicks Process."""

        filename = self.get_selected_filename()

        if not filename:
            self.log_activity(
                "Processing cancelled: no file selected.",
                "Activity",
                "warning"
            )
            return

        if filename not in self.tested_file_status:
            messagebox.showwarning(
                "Validation Required",
                "Please validate this file before clicking Process."
            )
            self.log_activity(
                f"Processing blocked: {filename} has not been validated.",
                "Activity",
                "warning"
            )
            return

        # Begin one processing log. It is created lazily only if an actual
        # error is written, and all errors from this Process action share it.
        self.processing_active = True
        self.validation_log_active = True
        self.current_validation_log_file = None

        try:
            result = self.validation_results.get(filename)

            # Validation results are held in memory. If the app was restarted
            # after validation, retrieve and revalidate the same server file
            # now, because Process is the action that creates output files.
            if result is None:
                try:
                    file_data = self.ftp_connection.read_file(filename)
                    errors = self.validator.validate(filename, file_data)
                except Exception as error:
                    self.log_activity(
                        f"{filename}: Unable to prepare file for processing: "
                        f"{error}",
                        "Invalid",
                        "error"
                    )
                    return

                result = {
                    "file_data": file_data,
                    "errors": list(errors),
                    "status": "Invalid" if errors else "Valid",
                }
                self.validation_results[filename] = result

                # Refresh a status that may have changed since the last run.
                self.update_file_status(filename, result["status"])
                self.save_validation_result(filename, result["status"])

            file_data = result["file_data"]
            errors = result["errors"]
            status = result["status"]

            if status == "Invalid":
                # Keep detailed validation errors in the separate text log.
                # The Process result itself is reported only in Activity.
                for validation_error in errors:
                    self.save_error_log(
                        f"{filename}: {validation_error}",
                        "VALIDATION ERROR"
                    )

                saved_path = self.save_invalid_file(filename, file_data)

            else:
                saved_path = self.save_valid_file(filename, file_data)

            # Report the successful save in the Activity tab for either case.
            # The save helpers already log the underlying reason on failure.
            if saved_path:
                self.log_activity(
                    f"File saved to: {saved_path}",
                    "Activity",
                    "normal"
                )

        finally:
            self.validation_log_active = False
            self.processing_active = False
            self.current_validation_log_file = None

    def on_download(self):
        """Download the selected remote file to the Download Directory."""

        filename = self.get_selected_filename()

        if not filename:
            self.log_activity(
                "Download cancelled: no file selected.",
                "Activity",
                "warning"
            )
            return

        try:
            file_data = self.ftp_connection.read_file(filename)
            saved_path = self.save_downloaded_file(filename, file_data)

        except Exception as error:
            message = f"Download failed for '{filename}': {error}"
            self.log_activity(message, "Activity", "error")
            messagebox.showerror("Download Failed", str(error))
            return

        self.log_activity(
            f"File saved to: {saved_path}",
            "Activity",
            "normal"
        )

        messagebox.showinfo(
        "Download Successful",
         f"'{filename}' has been downloaded successfully!\n\n"
        )

    def on_refresh(self):

        if not self.ftp_connection.is_connected():

            self.connected = False
            self.connection_status.set("Disconnected")

            self.header_indicator.configure(
                fg=self.colors["red"]
            )

            messagebox.showwarning(
                "Not Connected",
                "Please connect to the FTP server first."
            )

            return

        try:

            files = self.ftp_connection.list_files()

            self.all_files = []

            for file_data in files:
                values = list(file_data)

                if len(values) > 4:
                    values[4] = self.tested_file_status.get(
                        values[0],
                        values[4]
                    )

                self.all_files.append(tuple(values))

            self.display_files(self.all_files)

            self.selected_file.set("No file selected")

            self.log_activity(
                f"Retrieved {len(files)} files from the FTP server.",
                "Activity",
                "success"
            )

        except ftplib.all_errors + (ConnectionError,) as error:

            self.log_activity(
                f"Unable to retrieve server files: {error}",
                "Activity",
                "error"
            )

            messagebox.showerror(
                "Server Error",
                str(error)
            )

    def on_statistics(self):

        total = len(self.all_files)

        valid = sum(
            1 for file_data in self.all_files
            if file_data[4] == "Valid"
        )

        invalid = sum(
            1 for file_data in self.all_files
            if file_data[4] == "Invalid"
        )

        pending = total - valid - invalid

        messagebox.showinfo(
            "File Statistics",
            f"Total Files: {total}\n\n"
            f"Valid: {valid}\n"
            f"Invalid: {invalid}\n"
            f"Pending: {pending}\n\n"
            "Statistics are based on the current server file list."
        )

        self.log_activity(
            "File statistics viewed.",
            "Activity",
            "normal"
        )

    # ==================================================
    # HELP
    # ==================================================

    def show_help(self):

        messagebox.showinfo(
            "Application Help",
            "GEA DATA PROCESSOR\n\n"
            "1. Enter your FTP connection details.\n"
            "2. Connect to the server.\n"
            "3. Search and select a file.\n"
            "4. Use Validate to validate a selected file.\n"
            "5. Click Process to save valid files to Archive or rejected files to Error.\n"
            "6. Use Download to save a selected server file to Download Directory.\n"
            "7. Error text logs are created when Process records validation errors.\n"
            "8. Monitor activity through the log tabs.\n"
            "9. Use Open Error Logs to view text files containing actual errors only.\n"
            "10. Use Clear Activity Logs to clear the visible logs."
        )


# ======================================================
# APPLICATION ENTRY POINT
# ======================================================

if __name__ == "__main__":

    root = tk.Tk()

    ftp_connection = FTPConnection()

    app = GEADataProcessor(
        root,
        ftp_connection
    )

    root.mainloop()
