"""Validation tests for the expanded compression option set."""

import pytest

from app.processing import parse_compress_options


def test_defaults_are_safe():
    options = parse_compress_options({})
    assert options == {
        "quality": 80,
        "max_width": None,
        "max_height": None,
        "output_format": "original",
        "resize_mode": "fit",
        "auto_rotate": True,
        "grayscale": False,
        "sharpen": False,
        "keep_metadata": False,
    }


def test_form_strings_are_normalised():
    options = parse_compress_options(
        {
            "quality": "65",
            "max_width": "800",
            "max_height": "600",
            "output_format": "WEBP",
            "resize_mode": "COVER",
            "auto_rotate": "1",
            "grayscale": "true",
            "sharpen": "0",
            "keep_metadata": "",
        }
    )
    assert options["quality"] == 65
    assert options["resize_mode"] == "cover"
    assert options["output_format"] == "webp"
    assert options["auto_rotate"] is True
    assert options["grayscale"] is True
    assert options["sharpen"] is False
    assert options["keep_metadata"] is False


@pytest.mark.parametrize(
    "values",
    [
        {"quality": "0"},
        {"quality": "101"},
        {"quality": "many"},
        {"max_width": "15"},
        {"output_format": "gif"},
        {"resize_mode": "unknown"},
        {"resize_mode": "cover", "max_width": "640"},
    ],
)
def test_invalid_options_are_rejected(values):
    with pytest.raises(ValueError):
        parse_compress_options(values)
