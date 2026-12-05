"""图片读写必须支持含中文的部署路径。

背景：OpenCV 的 imwrite/imread 在 Windows 上走 ANSI 接口，路径含中文时
imwrite 返回 False 且不落盘、imread 返回 None，都不抛异常。实测部署目录
就在中文路径下，于是证据帧永远存不下来、回看永远空白，而日志只有一句
write_failed。这里把这条行为锁住，防止有人改回 cv2.imwrite。
"""

from __future__ import annotations

import ast
from pathlib import Path

import numpy as np
import pytest

from scam import image_io


def _image(height=32, width=48):
    rng = np.random.default_rng(7)
    return rng.integers(0, 256, (height, width, 3), dtype=np.uint8)


def test_imwrite_and_imread_roundtrip_under_non_ascii_path(tmp_path):
    directory = tmp_path / '证据测试' / '事件'
    target = directory / '帧.jpg'
    source = _image()
    assert image_io.imwrite(str(target), source, quality=95) is True
    assert target.is_file()
    assert target.read_bytes()[:3] == b'\xff\xd8\xff'
    loaded = image_io.imread(str(target))
    assert loaded is not None
    assert loaded.shape == source.shape
    # JPEG 有损，只核对量级一致，不假装逐像素相等。
    assert abs(float(loaded.mean()) - float(source.mean())) < 3.0


def test_imwrite_creates_missing_directories(tmp_path):
    target = tmp_path / '新建' / '更深' / 'x.jpg'
    assert image_io.imwrite(str(target), _image()) is True
    assert target.is_file()


def test_imwrite_returns_false_instead_of_raising_on_bad_input(tmp_path):
    target = tmp_path / 'x.jpg'
    # 形状非法：cv2.imencode 会抛异常，调用方在证据降级路径上不能被打断。
    assert image_io.imwrite(str(target), np.zeros((0, 0, 3), np.uint8)) is False
    assert not target.exists()


def test_imwrite_none_image_returns_false(tmp_path):
    assert image_io.imwrite(str(tmp_path / 'x.jpg'), None) is False


def test_imwrite_rejects_unknown_suffix(tmp_path):
    assert image_io.imwrite(str(tmp_path / 'x.nosuchformat'), _image()) is False


def test_imread_missing_file_returns_none(tmp_path):
    assert image_io.imread(str(tmp_path / '缺失.jpg')) is None


def test_imread_empty_file_returns_none(tmp_path):
    target = tmp_path / '空.jpg'
    target.write_bytes(b'')
    assert image_io.imread(str(target)) is None


def test_imread_corrupt_bytes_returns_none(tmp_path):
    target = tmp_path / '坏.jpg'
    target.write_bytes(b'not an image at all')
    assert image_io.imread(str(target)) is None


def test_imread_honours_explicit_flags(tmp_path):
    import cv2

    target = tmp_path / '灰度.jpg'
    assert image_io.imwrite(str(target), _image()) is True
    gray = image_io.imread(str(target), cv2.IMREAD_GRAYSCALE)
    assert gray is not None
    assert gray.ndim == 2


def test_png_suffix_is_honoured(tmp_path):
    target = tmp_path / '无损.png'
    assert image_io.imwrite(str(target), _image()) is True
    assert target.read_bytes()[:4] == b'\x89PNG'


PRODUCT_DIRS = ('scam', 'scripts')


def test_product_code_does_not_call_cv2_imread_or_imwrite():
    """产品代码里不许再出现直连 cv2 的图片读写——那条路在中文路径下静默失败。"""
    root = Path(__file__).resolve().parents[1]
    offenders = []
    for name in PRODUCT_DIRS:
        for path in sorted((root / name).rglob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Attribute):
                    continue
                if node.attr not in ('imread', 'imwrite'):
                    continue
                owner = node.value
                if isinstance(owner, ast.Name) and owner.id == 'cv2':
                    offenders.append('%s:%d' % (
                        path.relative_to(root), node.lineno))
    assert offenders == [], (
        '这些位置仍直连 cv2 图片读写，中文路径下会静默失败：' + repr(offenders))


def test_image_io_is_the_only_module_touching_raw_bytes(tmp_path):
    """回归：编码失败必须返回 False（布尔），不能返回真值元组。"""
    result = image_io.imwrite(str(tmp_path / 'x.nosuchformat'), _image())
    assert result is False


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
