import csv
import io

import pytest
from main import DataValidation


# Create a reusable DataValidation object for each test.
@pytest.fixture
def validator():
    return DataValidation()


# Provide a copy of the expected CSV headers for header testing.
@pytest.fixture
def valid_headers():
    return DataValidation.EXPECTED_HEADERS.copy()


# Generate a sample valid sensor row containing 12 CSV values.
def make_valid_row(sensor_id="1"):
    return [
        sensor_id,
        "12:00:00",
        "1.234",
        "2.345",
        "3.456",
        "4.567",
        "5.678",
        "6.789",
        "7.890",
        "8.901",
        "9.012",
        "9.990",
    ]


# Convert sample headers and rows into UTF-8 encoded CSV data.
def make_csv_file(rows=None, headers=None):
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(headers or DataValidation.EXPECTED_HEADERS)

    if rows:
        writer.writerows(rows)

    return output.getvalue().encode("utf-8")


# 1. Verify that a filename with the correct format and timestamp is accepted.
def test_valid_filename_is_accepted(validator):
    assert validator.validate_filename("AQ_DATA_20261208120000.csv") == []


# 2. Check that filenames with an incorrect format are rejected.
def test_invalid_filename_format_is_rejected(validator):
    errors = validator.validate_filename("air_quality.csv")

    assert errors
    assert "Incorrect filename format" in errors[0]


# 3. Verify that an invalid date or time in the filename is detected.
def test_invalid_date_in_filename_is_rejected(validator):
    errors = validator.validate_filename("AQ_DATA_20261340120000.csv")

    assert errors
    assert "invalid date or time" in errors[0]


# 4. Check that an empty file is detected and rejected.
def test_empty_file_is_rejected(validator):
    errors = validator.validate_empty_file(b"")

    assert errors == ["The file is empty (0 bytes)."]


# 5. Verify that a file containing data passes the empty-file validation.
def test_non_empty_file_is_accepted(validator):
    assert validator.validate_empty_file(b"some data") == []


# 6. Check that valid UTF-8 encoded data is decoded correctly.
def test_valid_utf8_encoding_is_accepted(validator):
    text, errors = validator.validate_encoding("sensor data".encode("utf-8"))

    assert text == "sensor data"
    assert errors == []


# 7. Verify that invalid UTF-8 encoded data is rejected.
def test_invalid_utf8_encoding_is_rejected(validator):
    text, errors = validator.validate_encoding(b"\xff\xfe\xfa")

    assert text is None
    assert "not valid UTF-8" in errors[0]


# 8. Check that all required CSV headers are present and correctly positioned.
def test_correct_headers_are_accepted(validator, valid_headers):
    errors, positions = validator.validate_headers(valid_headers)

    assert errors == []
    assert positions["sensor_id"] == 0
    assert positions["VOC"] == 11


# 9. Verify that missing required CSV headers are reported.
def test_missing_header_is_reported(validator, valid_headers):
    valid_headers.remove("VOC")

    errors, _ = validator.validate_headers(valid_headers)

    assert any("Missing or incorrectly named headers" in error for error in errors)


# 10. Check that unexpected or misspelt CSV headers are detected.
def test_unexpected_header_is_reported(validator, valid_headers):
    valid_headers.append("unexpected_column")

    errors, _ = validator.validate_headers(valid_headers)

    assert any("Unexpected or misspelt headers" in error for error in errors)


# 11. Verify that duplicate CSV headers are detected.
def test_duplicate_header_is_reported(validator, valid_headers):
    valid_headers.append("sensor_id")

    errors, positions = validator.validate_headers(valid_headers)

    assert any("Duplicate headers" in error for error in errors)
    assert positions == {}


# 12. Check that CSV headers appearing in the wrong order are rejected.
def test_header_order_is_checked(validator, valid_headers):
    valid_headers[0], valid_headers[1] = valid_headers[1], valid_headers[0]

    errors, _ = validator.validate_headers(valid_headers)

    assert "CSV headers are in the wrong order." in errors


# 13. Verify that a sensor ID already recorded in the set is rejected.
def test_duplicate_sensor_id_is_rejected(validator, valid_headers):
    row = make_valid_row("10")
    positions = {header: index for index, header in enumerate(valid_headers)}
    seen_sensor_ids = {"10"}

    errors = validator.validate_sensor_id(
        row, 2, positions, seen_sensor_ids
    )

    assert any("duplicated sensor_id" in error for error in errors)


# 14. Check that a missing or empty sensor ID is reported.
def test_missing_sensor_id_is_reported(validator, valid_headers):
    row = make_valid_row("")
    positions = {header: index for index, header in enumerate(valid_headers)}

    errors = validator.validate_sensor_id(row, 2, positions, set())

    assert "Row 2: sensor_id is missing." in errors


# 15. Verify that sensor readings with exactly three decimal places are accepted.
def test_reading_with_three_decimal_places_is_accepted(validator):
    assert validator.validate_reading("1.234", "PM10", 2) == []
    assert validator.validate_reading("9.990", "VOC", 2) == []


# 16. Check that readings with invalid decimal formats are rejected.
@pytest.mark.parametrize("value", ["1.23", "1.2345", "abc"])
def test_reading_with_invalid_format_is_rejected(validator, value):
    errors = validator.validate_reading(value, "PM10", 2)

    assert errors
    assert "3 decimal places" in errors[0]


# 17. Verify that sensor readings exceeding the maximum value of 9.99 are rejected.
def test_reading_above_9_99_is_rejected(validator):
    errors = validator.validate_reading("9.991", "PM10", 2)

    assert "exceeds 9.99" in errors[0]


# 18. Check that missing sensor readings are reported.
def test_missing_reading_is_reported(validator):
    errors = validator.validate_reading("", "PM10", 2)

    assert "Row 2: PM10 is missing." in errors


# 19. Verify that a valid CSV file passes the complete validation chain.
def test_valid_csv_passes_full_validation(validator):
    file_data = make_csv_file([make_valid_row()])

    errors = validator.validate(
        "AQ_DATA_20261208120000.csv",
        file_data
    )

    assert errors == []


# 20. Check that an invalid filename stops the full validation chain.
def test_invalid_filename_stops_full_validation(validator):
    file_data = make_csv_file([make_valid_row()])

    errors = validator.validate("wrong_name.csv", file_data)

    assert len(errors) == 1
    assert "Incorrect filename format" in errors[0]


# 21. Verify that duplicate sensor IDs across multiple CSV rows are detected.
def test_duplicate_sensor_ids_in_csv_are_reported(validator, valid_headers):
    rows = [make_valid_row("5"), make_valid_row("5")]
    reader = iter(rows)
    positions = {header: index for index, header in enumerate(valid_headers)}

    errors = validator.validate_rows(reader, positions)

    assert any("duplicated sensor_id" in error for error in errors)


# 22. Check that a CSV containing headers but no data rows is rejected.
def test_csv_with_no_data_rows_is_rejected(validator, valid_headers):
    positions = {header: index for index, header in enumerate(valid_headers)}

    errors = validator.validate_rows(iter([]), positions)

    assert "The CSV contains headers but no data rows." in errors


# 23. Verify that CSV rows with an incorrect number of columns are rejected.
def test_row_with_wrong_number_of_columns_is_rejected(validator, valid_headers):
    row = make_valid_row()[:-1]
    positions = {header: index for index, header in enumerate(valid_headers)}

    errors = validator.validate_rows(iter([row]), positions)

    assert any("expected 12 columns" in error for error in errors)


# 24. Verify that valid CSV content passes the content-validation stage.
def test_valid_file_content_passes_validation(validator):
    file_data = make_csv_file([make_valid_row()])

    errors = validator.validate_file_content(file_data)

    assert errors == []



    