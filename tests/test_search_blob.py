"""search 关键词对压缩 BLOB 行的解压匹配单元测试（纯合成样本，不依赖真机）。

覆盖票 03 的修复：SQL `message_content LIKE` 对 zstd 压缩 BLOB 恒不命中，
新增候选内解压 + Python 侧比对通路；明文 LIKE 通路行为保持不变（超集）。

运行: 在 wechat-cli 目录下 `python -m unittest discover -s tests -v`
"""

import hashlib
import sqlite3
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

import zstandard as zstd

from wechat_cli.core import messages
from wechat_cli.core.messages import collect_chat_search

# local_type 编码: base 49 (appmsg) | sub 33 (小程序) << 32
MINIAPP_LOCAL_TYPE = (33 << 32) | 49
TEXT_LOCAL_TYPE = 1

# 合成小程序 XML：关键词「小测宝」只出现在 des/sourcedisplayname，
# 不在格式化后的 [小程序] {title} 里 —— 验证按解压后原始内容比对。
MINIAPP_XML = """<msg>
  <appmsg appid="" sdkver="0">
    <title>测试小程序|分享标题 QuarkBrowser</title>
    <des>小测宝</des>
    <type>33</type>
    <sourceusername>gh_testid123456@app</sourceusername>
    <sourcedisplayname>小测宝</sourcedisplayname>
    <weappinfo>
      <username><![CDATA[gh_testid123456@app]]></username>
      <pagepath><![CDATA[pages/home/home.html]]></pagepath>
    </weappinfo>
  </appmsg>
</msg>"""

OTHER_XML = '<msg><appmsg><type>33</type><title>无关内容</title><des>无关</des></appmsg></msg>'


def _zstd(data: bytes) -> bytes:
    return zstd.ZstdCompressor().compress(data)


class SearchBlobTestBase(unittest.TestCase):
    """建一个对齐真实 WCDB schema 的临时分表（message_content 声明 TEXT，
    与实库 table_info 一致：插入 str 落 TEXT、插入 bytes 落 BLOB）。"""

    def setUp(self):
        fd = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
        fd.close()
        self.db_path = fd.name
        self.table = 'Msg_' + hashlib.md5('filehelper'.encode()).hexdigest()
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            f'CREATE TABLE [{self.table}] (local_id INTEGER PRIMARY KEY, local_type INTEGER, '
            'create_time INTEGER, real_sender_id INTEGER, message_content TEXT, '
            'WCDB_CT_message_content INTEGER, packed_info_data BLOB)')
        self.conn = conn
        self.next_id = 1

    def tearDown(self):
        self.conn.close()
        Path(self.db_path).unlink(missing_ok=True)

    def insert(self, local_type, create_time, content, ct):
        self.conn.execute(
            f'INSERT INTO [{self.table}] VALUES (?, ?, ?, 0, ?, ?, NULL)',
            (self.next_id, local_type, create_time, content, ct))
        # collect_chat_search 另开连接读库，必须提交后才可见
        self.conn.commit()
        self.next_id += 1

    def search(self, keyword, **kwargs):
        ctx = {'query': 'filehelper', 'username': 'filehelper', 'display_name': '文件传输助手',
               'db_path': self.db_path, 'table_name': self.table, 'message_tables': [],
               'is_group': False}
        entries, failures = collect_chat_search(
            ctx, {}, keyword, lambda u, n: u, **kwargs)
        return [line for _, line in entries], failures


class ZstdBlobHitTest(SearchBlobTestBase):
    def test_zstd_blob_hit_by_xml_only_keyword(self):
        # 「小测宝」只在压缩 XML 的 des 里，格式化行看不到它——必须按原始内容命中
        self.insert(MINIAPP_LOCAL_TYPE, 1796745151, _zstd(MINIAPP_XML.encode()), 4)
        lines, failures = self.search('小测宝')
        self.assertEqual(len(lines), 1, lines)
        self.assertEqual(failures, [])
        # 输出行格式与既有契约一致：[时间] [会话] [小程序] {title}
        self.assertRegex(
            lines[0],
            r'^\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\] \[文件传输助手\] \[小程序\] 测试小程序\|分享标题 ')

    def test_keyword_in_title_of_blob_row_hit(self):
        self.insert(MINIAPP_LOCAL_TYPE, 1796745151, _zstd(MINIAPP_XML.encode()), 4)
        lines, _ = self.search('分享标题')
        self.assertEqual(len(lines), 1)

    def test_non_matching_blob_excluded(self):
        self.insert(MINIAPP_LOCAL_TYPE, 1796745151, _zstd(OTHER_XML.encode()), 4)
        lines, failures = self.search('小测宝')
        self.assertEqual(lines, [])
        self.assertEqual(failures, [])

    def test_case_insensitive_like_parity(self):
        # SQLite LIKE 对 ASCII 大小写不敏感；blob 通路用 lower() 对齐
        self.insert(MINIAPP_LOCAL_TYPE, 1796745151, _zstd(MINIAPP_XML.encode()), 4)
        lines, _ = self.search('QUARKBROWSER')
        self.assertEqual(len(lines), 1, lines)


class PlainTextRegressionTest(SearchBlobTestBase):
    def test_plain_text_like_unchanged(self):
        self.insert(TEXT_LOCAL_TYPE, 1001, '请用夸克网盘查看', 0)
        self.insert(TEXT_LOCAL_TYPE, 1002, '无关消息', 0)
        lines, failures = self.search('夸克')
        self.assertEqual(len(lines), 1)
        self.assertIn('夸克', lines[0])
        self.assertEqual(failures, [])

    def test_plain_text_case_insensitive_still_via_sql(self):
        self.insert(TEXT_LOCAL_TYPE, 1001, 'open quark now', 0)
        lines, _ = self.search('QUARK')
        self.assertEqual(len(lines), 1)

    def test_plaintext_stored_as_blob_not_duplicated(self):
        # 明文以 BLOB 存储的行：LIKE 也能命中，blob 通路必须按 local_id 去重，不多召
        self.insert(TEXT_LOCAL_TYPE, 1001, '夸克网盘分享'.encode(), 0)
        lines, _ = self.search('夸克')
        self.assertEqual(len(lines), 1, lines)


class DecoyAndBlindSpotTest(SearchBlobTestBase):
    def test_lz4_decoy_form_no_false_hit(self):
        # ct=10（lz4）干扰形态：无论环境有无 lz4 依赖，都不得误报命中、不得崩溃
        # （本 venv 无 lz4 模块 → 按解压失败登记盲区；若有 lz4，zlib 数据解不开
        # 会回退为二进制乱码文本，关键词不在其中 → 仍不误报）
        decoy = zlib.compress(b'<msg>LIANGCHIBAO-hidden-in-lz4-style-decoy</msg>')
        self.insert(MINIAPP_LOCAL_TYPE, 1796745151, decoy, 10)
        self.insert(TEXT_LOCAL_TYPE, 1001, '正常文本', 0)
        lines, failures = self.search('LIANGCHIBAO')
        self.assertEqual(lines, [], '不可解压的干扰 blob 不应误报命中')
        for f in failures:
            self.assertIn('解压失败', f)

    def test_broken_zstd_blob_no_hit_with_warning(self):
        self.insert(MINIAPP_LOCAL_TYPE, 1796745151, b'\x28\xb5\x2f\xfd' + b'corrupted', 4)
        lines, failures = self.search('小测宝')
        self.assertEqual(lines, [])
        self.assertEqual(len(failures), 1)
        self.assertIn('解压失败', failures[0])

    def test_scan_cap_records_honest_warning(self):
        # 候选上限打满：必须留下「已扫描上限」的诚实告警（盲区登记）
        for _ in range(5):
            self.insert(MINIAPP_LOCAL_TYPE, 1796745151, _zstd(OTHER_XML.encode()), 4)
        with mock.patch.object(messages, '_SEARCH_BLOB_SCAN_LIMIT', 3):
            lines, failures = self.search('不存在的词')
        self.assertEqual(lines, [])
        self.assertEqual(len(failures), 1)
        self.assertIn('扫描上限 3 行', failures[0])


class WindowAndTypeFilterTest(SearchBlobTestBase):
    def test_time_window_applies_to_blob_candidates(self):
        self.insert(MINIAPP_LOCAL_TYPE, 1000, _zstd(MINIAPP_XML.encode()), 4)
        self.insert(MINIAPP_LOCAL_TYPE, 2000, _zstd(MINIAPP_XML.encode()), 4)
        lines, _ = self.search('小测宝', start_ts=1500, end_ts=2500)
        self.assertEqual(len(lines), 1)
        lines, _ = self.search('小测宝')
        self.assertEqual(len(lines), 2)

    def test_msg_type_filter_applies_to_blob_candidates(self):
        self.insert(MINIAPP_LOCAL_TYPE, 1000, _zstd(MINIAPP_XML.encode()), 4)
        self.insert(TEXT_LOCAL_TYPE, 1001, '小测宝的文本消息', 0)
        # link=(49,)：小程序 blob 行参与匹配，文本行不在 LIKE 通路里也不该混进来
        lines, _ = self.search('小测宝', msg_type_filter=(49,))
        self.assertEqual(len(lines), 1)
        self.assertIn('[小程序]', lines[0])
        # text=(1,)：blob 是 base49，应被类型过滤排除
        lines, _ = self.search('小测宝', msg_type_filter=(1,))
        self.assertEqual(len(lines), 1)
        self.assertNotIn('[小程序]', lines[0])


if __name__ == '__main__':
    unittest.main()
