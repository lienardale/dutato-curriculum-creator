"""Tests for extractors/office.py on real .docx and .pptx files built in tmp_path."""

from __future__ import annotations

import os
from io import BytesIO

import docx
import pptx
import pymupdf
import pytest

import _compat  # noqa: F401

from extractors import extract_source


@pytest.fixture
def picture() -> BytesIO:
    # noise, because the extractor skips images under 2 KB
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, 80, 60, os.urandom(80 * 60 * 3), False)
    return BytesIO(pixmap.tobytes("png"))


def test_docx_headings_and_image(tmp_path, picture):
    document = docx.Document()
    document.add_heading("Networking", 1)
    document.add_paragraph("Packets travel.")
    document.add_heading("Routing", 2)
    document.add_paragraph("Routers forward.")
    document.add_picture(picture)
    document.save(tmp_path / "net.docx")

    result = extract_source(str(tmp_path / "net.docx"), images_dir=str(tmp_path / "images"))

    text = "\n".join(s["title"] + "\n" + s["content"] for s in result["sections"])
    assert "Networking" in text and "Routing" in text
    assert "Packets travel." in text and "Routers forward." in text
    assert len(list((tmp_path / "images").iterdir())) == 1


def test_pptx_slides_and_image(tmp_path, picture):
    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[1])
    slide.shapes.title.text = "Caching"
    slide.placeholders[1].text = "Keep hot data close"
    slide.shapes.add_picture(picture, 0, 0)
    deck.save(tmp_path / "deck.pptx")

    result = extract_source(str(tmp_path / "deck.pptx"), images_dir=str(tmp_path / "images"))

    assert [s["title"] for s in result["sections"]] == ["Caching"]
    assert "Keep hot data close" in result["sections"][0]["content"]
    assert len(list((tmp_path / "images").iterdir())) == 1
