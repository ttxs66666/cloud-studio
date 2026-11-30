"""Registration-only checks: no device, network, authorization or PC operations."""
import asyncio
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import json
import pc_catalog as catalog_module
import local_mcp


EXPECTED_TOOL_NAMES = frozenset('''
pc_list_devices pc_connect pc_end_control pc_list_directory pc_glob pc_grep pc_read
pc_edit pc_write pc_shell pc_send_to_pc pc_fetch_from_pc pc_desktop
'''.split())


class ToolAllowlistTests(unittest.TestCase):
    def test_current_13_are_complete_and_deferred(self):
        catalog = asyncio.run(local_mcp.mcp.list_tools())
        self.assertEqual(len(EXPECTED_TOOL_NAMES), 13)
        self.assertEqual(catalog_module.APPROVED_NAMES, EXPECTED_TOOL_NAMES)
        self.assertEqual({tool.name for tool in catalog}, EXPECTED_TOOL_NAMES)
        schemas = {tool.name: tool.inputSchema for tool in catalog}
        self.assertEqual(schemas, json.loads((ROOT / 'tool-schemas.json').read_text(encoding='utf-8')))
        self.assertEqual([name for name, schema in schemas.items() if 'device_id' in schema['properties']], ['pc_connect'])
        for tool in catalog:
            with self.subTest(tool=tool.name):
                self.assertIs(tool.model_dump(by_alias=True)['_meta']['anthropic/alwaysLoad'], False)

    def test_unapproved_decorator_and_alias_and_direct_registration_are_unavailable(self):
        server = catalog_module.PCServer('unapproved-registration-test')
        calls = []

        @server.tool()
        def future_pc_capability() -> str:
            calls.append('decorator')
            return 'must not run'

        @server.tool(name='future_pc_alias')
        def read_file() -> str:
            calls.append('alias')
            return 'must not run'

        def future_direct_capability() -> str:
            calls.append('direct')
            return 'must not run'

        server.add_tool(future_direct_capability)
        server.add_tool(read_file, 'future_positional_alias')
        self.assertEqual(asyncio.run(server.list_tools()), [])
        for name in ('future_pc_capability', 'future_pc_alias',
                     'future_direct_capability', 'future_positional_alias'):
            with self.subTest(tool=name):
                with self.assertRaisesRegex(Exception, 'Unknown tool'):
                    asyncio.run(server.call_tool(name, {}))
        self.assertEqual(calls, [])


if __name__ == '__main__':
    unittest.main(verbosity=2)
