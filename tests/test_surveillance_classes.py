"""监控里能产生行动的主体不止人：默认检测类别必须覆盖车、动物与可携带物。

真实偏差：默认只开 person，车经过、动物走过只留下"画面发生变化"，用户
拿不到任何语义。基础设施本来就支持 COCO 80 类，是产品默认值把它限死了。
"""

from scam import detector_base as db


def test_action_subjects_cover_moving_things():
    names = set(db.ACTION_SUBJECT_CLASSES)
    assert "person" in names
    for expected in ("car", "truck", "bus", "bicycle", "motorcycle",
                     "dog", "cat", "bird"):
        assert expected in names, expected


def test_static_furniture_is_not_default():
    """椅子杯子床不自己行动，进默认会刷屏；需要时按相机加。"""
    names = set(db.DEFAULT_SURVEILLANCE_CLASSES)
    for static in ("chair", "couch", "bed", "dining table", "toilet"):
        assert static not in names, static


def test_portable_items_are_included():
    names = set(db.DEFAULT_SURVEILLANCE_CLASSES)
    for item in ("backpack", "suitcase", "umbrella"):
        assert item in names, item


def test_default_classes_are_all_valid_coco_names():
    valid = set(db.COCO_CLASSES)
    for name in db.DEFAULT_SURVEILLANCE_CLASSES:
        assert name in valid, name
    assert len(set(db.DEFAULT_SURVEILLANCE_CLASSES)) == len(
        db.DEFAULT_SURVEILLANCE_CLASSES), "默认类别不得重复"


def test_label_indices_resolve_default_classes():
    indices = db.label_indices_for(db.DEFAULT_SURVEILLANCE_CLASSES)
    assert len(indices) == len(db.DEFAULT_SURVEILLANCE_CLASSES)
    assert len(set(indices)) == len(indices)
