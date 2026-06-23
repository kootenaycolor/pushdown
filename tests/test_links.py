"""Unit tests for links.py — Drive ID + resource-key extraction."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from links import (  # noqa: E402
    KIND_FILE, KIND_FOLDER, KIND_UNKNOWN,
    extract_id, parse_drive_link, resource_key_header,
)

FILE_ID = "1A2b3C4d5E6f7G8h9I0jKlMnOpQrStUvW"
FOLDER_ID = "0B1c2D3e4F5g6H7i8J9k0LmNoPqRsTuVwX"
RKEY = "0-AbCdEf123"


def test_file_view_link():
    p = parse_drive_link(f"https://drive.google.com/file/d/{FILE_ID}/view?usp=sharing")
    assert p.file_id == FILE_ID
    assert p.kind == KIND_FILE
    assert p.resource_key is None


def test_folder_link():
    p = parse_drive_link(f"https://drive.google.com/drive/folders/{FOLDER_ID}")
    assert p.file_id == FOLDER_ID
    assert p.kind == KIND_FOLDER


def test_folder_link_with_user_segment():
    p = parse_drive_link(f"https://drive.google.com/drive/u/0/folders/{FOLDER_ID}")
    assert p.file_id == FOLDER_ID
    assert p.kind == KIND_FOLDER


def test_open_id_link():
    p = parse_drive_link(f"https://drive.google.com/open?id={FILE_ID}")
    assert p.file_id == FILE_ID
    assert p.kind == KIND_UNKNOWN


def test_uc_download_link():
    p = parse_drive_link(
        f"https://drive.google.com/uc?id={FILE_ID}&export=download")
    assert p.file_id == FILE_ID


def test_resourcekey_in_query():
    p = parse_drive_link(
        f"https://drive.google.com/file/d/{FILE_ID}/view?resourcekey={RKEY}")
    assert p.file_id == FILE_ID
    assert p.resource_key == RKEY


def test_resourcekey_with_other_params():
    p = parse_drive_link(
        f"https://drive.google.com/file/d/{FILE_ID}/view"
        f"?usp=sharing&resourcekey={RKEY}")
    assert p.resource_key == RKEY


def test_open_id_with_resourcekey():
    p = parse_drive_link(
        f"https://drive.google.com/open?id={FILE_ID}&resourcekey={RKEY}")
    assert p.file_id == FILE_ID
    assert p.resource_key == RKEY


def test_google_doc_link():
    p = parse_drive_link(f"https://docs.google.com/document/d/{FILE_ID}/edit")
    assert p.file_id == FILE_ID
    assert p.kind == KIND_FILE


def test_spreadsheet_link():
    p = parse_drive_link(
        f"https://docs.google.com/spreadsheets/d/{FILE_ID}/edit#gid=0")
    assert p.file_id == FILE_ID


def test_presentation_link():
    p = parse_drive_link(f"https://docs.google.com/presentation/d/{FILE_ID}/edit")
    assert p.file_id == FILE_ID


def test_bare_id():
    p = parse_drive_link(FILE_ID)
    assert p.file_id == FILE_ID
    assert p.kind == KIND_UNKNOWN


def test_whitespace_trimmed():
    p = parse_drive_link(f"   https://drive.google.com/file/d/{FILE_ID}/view  ")
    assert p.file_id == FILE_ID


def test_angle_bracket_wrapped():
    p = parse_drive_link(f"<https://drive.google.com/file/d/{FILE_ID}/view>")
    assert p.file_id == FILE_ID


def test_empty_returns_none():
    assert parse_drive_link("") is None
    assert parse_drive_link("   ") is None
    assert parse_drive_link(None) is None


def test_garbage_returns_none():
    assert parse_drive_link("hello world") is None
    assert parse_drive_link("https://example.com/page") is None


def test_short_token_not_matched():
    # "view"/"edit" must never be mistaken for an ID.
    assert parse_drive_link("https://drive.google.com/file/d/view/edit") is None


def test_extract_id_convenience():
    assert extract_id(f"https://drive.google.com/file/d/{FILE_ID}/view") == FILE_ID
    assert extract_id("nope") is None


def test_resource_key_header():
    assert resource_key_header(FILE_ID, RKEY) == {
        "X-Goog-Drive-Resource-Keys": f"{FILE_ID}/{RKEY}"
    }
    assert resource_key_header(FILE_ID, None) == {}


def test_folder_priority_over_query_id():
    # A folders path plus a stray id= query → folder path wins.
    p = parse_drive_link(
        f"https://drive.google.com/drive/folders/{FOLDER_ID}?id={FILE_ID}")
    assert p.file_id == FOLDER_ID
    assert p.kind == KIND_FOLDER
