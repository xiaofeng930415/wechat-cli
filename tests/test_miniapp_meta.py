"""小程序 meta 提取与 history 对齐输出的单元测试（纯合成样本，不依赖真机）。

运行: 在 wechat-cli 目录下 `python -m unittest discover -s tests -v`
"""

import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

import zstandard as zstd

from wechat_cli.core.messages import (
    _build_history_line,
    _extract_miniapp_meta,
    collect_chat_history,
    decompress_content,
)

# local_type 编码: base 49 (appmsg) | sub 33 (小程序) << 32
MINIAPP_LOCAL_TYPE = (33 << 32) | 49
LINK_LOCAL_TYPE = (5 << 32) | 49
TEXT_LOCAL_TYPE = 1

# 合成样本：结构对齐调研文档实测的 appmsg XML（docs/research/
# 2026-12-09-wechat-miniapp-message-raw-content.md 第 3 节），值为本测试自造。
MINIAPP_XML = """<msg>
  <appmsg appid="" sdkver="0">
    <title>测试小程序|分享标题</title>
    <des>小测宝</des>
    <type>33</type>
    <appattach>
      <totallen>0</totallen>
      <cdnthumbmd5>deadbeefdeadbeefdeadbeefdeadbeef</cdnthumbmd5>
    </appattach>
    <sourceusername>gh_testid123456@app</sourceusername>
    <sourcedisplayname>小测宝</sourcedisplayname>
    <weappinfo>
      <username><![CDATA[gh_testid123456@app]]></username>
      <appid><![CDATA[wx0123456789abcdef]]></appid>
      <type>2</type>
      <version>282</version>
      <weappiconurl><![CDATA[https://mmbiz.qpic.cn/test/640?wx_fmt=png]]></weappiconurl>
      <pagepath><![CDATA[pages/home/home.html]]></pagepath>
    </weappinfo>
  </appmsg>
  <fromusername>wxid_fake</fromusername>
</msg>"""

# appid 为空的样本（调研实测：gh_ 原始 ID 才是稳定标识）
MINIAPP_XML_NO_APPID = MINIAPP_XML.replace(
    '<appid><![CDATA[wx0123456789abcdef]]></appid>', '<appid><![CDATA[]]></appid>'
)

TEXT_XML = '<msg><appmsg><type>5</type><title>普通链接</title></appmsg></msg>'
PLAIN_TEXT = '这是一条纯文本消息'


class ExtractMiniappMetaTest(unittest.TestCase):
    def test_full_fields(self):
        meta, warning = _extract_miniapp_meta(MINIAPP_XML, MINIAPP_LOCAL_TYPE, local_id=1)
        self.assertIsNone(warning)
        self.assertEqual(meta, {
            'gh_id': 'gh_testid123456@app',
            'appid': 'wx0123456789abcdef',
            'title': '测试小程序|分享标题',
            'des': '小测宝',
            'pagepath': 'pages/home/home.html',
            'version': '282',
            'icon_url': 'https://mmbiz.qpic.cn/test/640?wx_fmt=png',
        })

    def test_empty_appid_is_none(self):
        meta, warning = _extract_miniapp_meta(MINIAPP_XML_NO_APPID, MINIAPP_LOCAL_TYPE)
        self.assertIsNone(warning)
        self.assertIsNone(meta['appid'])
        self.assertEqual(meta['gh_id'], 'gh_testid123456@app')

    def test_text_message_has_no_meta(self):
        meta, warning = _extract_miniapp_meta(PLAIN_TEXT, TEXT_LOCAL_TYPE)
        self.assertIsNone(meta)
        self.assertIsNone(warning)

    def test_link_appmsg_has_no_meta(self):
        meta, warning = _extract_miniapp_meta(TEXT_XML, LINK_LOCAL_TYPE)
        self.assertIsNone(meta)
        self.assertIsNone(warning)

    def test_undecodable_content_degrades_with_warning(self):
        # _build_history_line 在解压失败时把 content 置为 '(无法解压)'
        meta, warning = _extract_miniapp_meta('(无法解压)', MINIAPP_LOCAL_TYPE, local_id=99)
        self.assertIsNone(meta)
        self.assertIsNotNone(warning)
        self.assertIn('local_id=99', warning)

    def test_broken_xml_degrades_with_warning(self):
        meta, warning = _extract_miniapp_meta('<msg><appmsg><type>33', MINIAPP_LOCAL_TYPE)
        self.assertIsNone(meta)
        self.assertIsNotNone(warning)

    def test_missing_appmsg_node_degrades_with_warning(self):
        meta, warning = _extract_miniapp_meta('<msg><other>1</other></msg>', MINIAPP_LOCAL_TYPE)
        self.assertIsNone(meta)
        self.assertIsNotNone(warning)

    def test_dangling_nodes_xml_with_entities_rejected(self):
        # _parse_xml_root 拒绝含 DONTTYPE/ENTITY 的内容，避免实体攻击
        evil = '<msg><!DOCTYPE foo [<!ENTITY x SYSTEM "file:///etc/passwd">]>' \
               '<appmsg><type>33</type><sourceusername>gh_x@app</sourceusername>' \
               '</appmsg></msg>'
        meta, warning = _extract_miniapp_meta(evil, MINIAPP_LOCAL_TYPE)
        self.assertIsNone(meta)
        self.assertIsNotNone(warning)

    def test_zstd_blob_path(self):
        # 真机小程序行走 ct==4 zstd；复用 decompress_content 后 meta 可解出
        blob = zstd.ZstdCompressor().compress(MINIAPP_XML.encode('utf-8'))
        content = decompress_content(blob, 4)
        meta, warning = _extract_miniapp_meta(content, MINIAPP_LOCAL_TYPE)
        self.assertIsNone(warning)
        self.assertEqual(meta['pagepath'], 'pages/home/home.html')

    def test_bad_zstd_blob_returns_none(self):
        self.assertIsNone(decompress_content(b'not-zstd-data', 4))


class BuildHistoryLineTest(unittest.TestCase):
    @staticmethod
    def _ctx():
        return {'query': 'filehelper', 'username': 'filehelper', 'display_name': '文件传输助手',
                'db_path': '/dev/null', 'table_name': 'Msg_x', 'is_group': False}

    def test_meta_returned_and_line_text_unchanged(self):
        row = (7, MINIAPP_LOCAL_TYPE, 1796745151, 0, MINIAPP_XML, 0, None)
        ts, line, meta, warning = _build_history_line(
            row, self._ctx(), {}, {}, lambda u, n: u)
        self.assertIsNone(warning)
        self.assertEqual(meta['title'], '测试小程序|分享标题')
        # text 行必须与改造前一致：仅 [小程序] {title}
        self.assertRegex(line, r'^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\] \[小程序\] ')

    def test_text_row_meta_is_none(self):
        row = (8, TEXT_LOCAL_TYPE, 1796745151, 0, PLAIN_TEXT, 0, None)
        ts, line, meta, warning = _build_history_line(
            row, self._ctx(), {}, {}, lambda u, n: u)
        self.assertIsNone(meta)
        self.assertIsNone(warning)
        self.assertIn(PLAIN_TEXT, line)


class CollectChatHistoryAlignmentTest(unittest.TestCase):
    """用合成 SQLite 分表验证 meta 与 messages[] 下标对齐、异常行降级。"""

    def _make_db(self, rows):
        db = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
        db.close()
        table = 'Msg_' + hashlib.md5('filehelper'.encode()).hexdigest()
        conn = sqlite3.connect(db.name)
        conn.execute(
            f'CREATE TABLE [{table}] (local_id INTEGER PRIMARY KEY, local_type INTEGER, '
            'create_time INTEGER, real_sender_id INTEGER, message_content BLOB, '
            'WCDB_CT_message_content INTEGER, packed_info_data BLOB)')
        conn.executemany(
            f'INSERT INTO [{table}] VALUES (?, ?, ?, ?, ?, ?, NULL)', rows)
        conn.commit()
        conn.close()
        return db.name, table

    def _collect(self, rows):
        path, table = self._make_db(rows)
        ctx = {'query': 'filehelper', 'username': 'filehelper', 'display_name': '文件传输助手',
               'db_path': path, 'table_name': table, 'message_tables': [], 'is_group': False}
        try:
            return collect_chat_history(ctx, {}, lambda u, n: u, limit=50)
        finally:
            Path(path).unlink(missing_ok=True)

    def test_alignment_mixed_rows(self):
        zblob = zstd.ZstdCompressor().compress(MINIAPP_XML.encode('utf-8'))
        rows = [
            (1, TEXT_LOCAL_TYPE, 1000, 0, PLAIN_TEXT.encode(), 0),
            (2, MINIAPP_LOCAL_TYPE, 1001, 0, zblob, 4),
            (3, TEXT_LOCAL_TYPE, 1002, 0, '第三条'.encode(), 0),
        ]
        lines, failures, metas = self._collect(rows)
        self.assertEqual(len(lines), 3)
        self.assertEqual(len(metas), 3)
        self.assertIsNone(metas[0])
        self.assertEqual(metas[1]['pagepath'], 'pages/home/home.html')
        self.assertIsNone(metas[2])
        self.assertEqual(failures, [])

    def test_unexpandable_miniapp_row_degrades(self):
        rows = [
            (1, TEXT_LOCAL_TYPE, 1000, 0, 'ok'.encode(), 0),
            (2, MINIAPP_LOCAL_TYPE, 1001, 0, b'\x00\x01broken-blob', 4),
        ]
        lines, failures, metas = self._collect(rows)
        self.assertEqual(len(lines), 2)
        self.assertEqual(len(metas), 2)
        self.assertIsNone(metas[1])
        self.assertEqual(len(failures), 1)
        self.assertIn('local_id=2', failures[0])
        # 文本行不受影响
        self.assertIn('ok', lines[0])


if __name__ == '__main__':
    unittest.main()
