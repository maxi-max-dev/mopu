"""Real device-a strip (2026-12-02): numbered tiles 2..6 visible after scrolling, then capa_add_image."""
import json
import unittest
from pathlib import Path

from mopu import xhs_editor
from mopu.publish_gallery import XHS

FIXTURE = Path(__file__).parent / 'fixtures/xhs-strip-scrolled-device-a-1202.json'
CLASSES = {'imageCount': 'android.widget.TextView', 'imageRv': 'androidx.recyclerview.widget.RecyclerView',
           'capa_add_image': 'android.widget.ImageView', 'editTitle': 'android.widget.EditText',
           'postNoteEditContentView': 'android.widget.EditText', 'capaLCBScrollView': 'android.widget.ScrollView'}


def frame():
    out = []
    for n in json.loads(FIXTURE.read_text())['nodes']:
        leaf = str(n.get('view') or '').rsplit('/', 1)[-1]
        out.append({'visible': True, 'password': False, 'package': XHS,
                    'class': CLASSES.get(leaf, 'android.widget.FrameLayout'), **n})
    return out


def by_view(nodes, leaf):
    return [n for n in nodes if str(n.get('view') or '').endswith('/' + leaf)]


class RealStrip(unittest.TestCase):
    def anchor(self, nodes):
        return by_view(nodes, 'editTitle')[0]

    def test_counts_six_from_last_ordinal_before_add_tile(self):
        nodes = frame()
        self.assertEqual(xhs_editor.photo_count(nodes, self.anchor(nodes)), 6)

    def test_refuses_without_add_tile_gap_or_duplicate(self):
        for change in ('no_add', 'gap', 'dup_label', 'tile_after_last'):
            with self.subTest(change=change):
                nodes = frame()
                labels = sorted(by_view(nodes, 'imageCount'), key=lambda n: n['bounds'][0])
                if change == 'no_add':
                    nodes = [n for n in nodes if n not in by_view(nodes, 'capa_add_image')]
                if change == 'gap':
                    labels[2]['text'] = '9'
                if change == 'dup_label':
                    nodes.append({**labels[1], 'node': 900})
                if change == 'tile_after_last':
                    add = by_view(nodes, 'capa_add_image')[0]
                    add['bounds'] = [add['bounds'][0] + 130, 89, add['bounds'][2] + 130, 206]
                    nodes.append({**by_view(nodes, 'capaItemImage')[0], 'node': 901, 'bounds': [581, 89, 698, 206]})
                self.assertIsNone(xhs_editor.photo_count(nodes, self.anchor(nodes)))

    def test_scrollable_strip_is_offered_for_forward_scroll(self):
        nodes = frame()
        row = by_view(nodes, 'imageRv')[0]
        row['scrollable'] = True
        self.assertEqual(xhs_editor.strip_scroll(nodes, self.anchor(nodes))['node'], row['node'])
        row['scrollable'] = False
        self.assertIsNone(xhs_editor.strip_scroll(nodes, self.anchor(nodes)))


SINGLE = Path(__file__).parent / 'fixtures/xhs-editor-single-device-a-952.json'


def single_frame():
    return [{'visible': True, 'password': False, 'package': XHS, 'enabled': True, **n}
            for n in json.loads(SINGLE.read_text())['nodes']]


class RealSingleImageStrip(unittest.TestCase):
    """XHS 9.52.0 shows no ordinal on a one-image strip; the add tile bounds it."""

    def anchor(self, nodes):
        return by_view(nodes, 'editTitle')[0]

    def test_counts_one_tile_followed_by_add(self):
        nodes = single_frame()
        self.assertEqual(xhs_editor.photo_count(nodes, self.anchor(nodes)), 1)

    def test_refuses_extra_tile_scrolling_row_or_missing_add(self):
        for change in ('second_tile', 'scrollable', 'no_add', 'add_other_row'):
            with self.subTest(change=change):
                nodes = single_frame()
                tile = by_view(nodes, 'capaItemImage')[0]
                add = by_view(nodes, 'capa_add_image')[0]
                if change == 'second_tile':
                    nodes.append({**tile, 'node': 900, 'bounds': [430, 146, 620, 336]})
                if change == 'scrollable':
                    by_view(nodes, 'imageRv')[0]['scrollable'] = True
                if change == 'no_add':
                    nodes.remove(add)
                if change == 'add_other_row':
                    add['bounds'] = [240, 150, 430, 340]
                self.assertIsNone(xhs_editor.photo_count(nodes, self.anchor(nodes)))
