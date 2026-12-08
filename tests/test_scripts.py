import json
import time
import unittest
from unittest.mock import AsyncMock, patch

import test_receipts
from mopu.scripts import BACK, FOREGROUND, TAP, TREE, TYPE


class ScriptTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_receipts.EndToEndContractTests.asyncSetUp
    asyncTearDown = test_receipts.EndToEndContractTests.asyncTearDown
    call = test_receipts.EndToEndContractTests.call
    editor = {'type': 'AutoCompleteTextView', 'id': 'search'}
    result = {'type': 'TextView', 'id': 'title', 'text': 'battery'}

    def setup_phone(self):
        self.package = 'test.settings'
        self.query = ''
        self.inputs = []
        self.duplicate = False
        self.suppress_result = False
        self.x = 10

        async def backend(tool, args, generation, guard, *_):
            guard()
            if tool == FOREGROUND:
                value = 'Foreground app: ' + self.package
            elif tool == TREE:
                self.c.device.observed_at = time.monotonic()
                self.c.device.observed_generation = generation
                row = f'AutoCompleteTextView id="search" text={json.dumps(self.query)} at={self.x},10 size=60x20'
                value = 'Display 0 · primary\n' + row
                if self.duplicate:
                    value += '\n' + row
                if self.query and not self.suppress_result:
                    value += '\nTextView id="title" text='+json.dumps(self.query)+' at=10,44 size=40x25'
            else:
                self.inputs.append((tool, args))
                if tool == TYPE:
                    self.query = args['text']
                value = 'dispatched'
            return {'content': [{'type':'text','text':value}]}

        self.c.device.backend = backend

    async def script(self, operation, **kwargs):
        return await self.call('script', operation=operation, **kwargs)

    async def record(self):
        await self.script('begin', name='search', keyword='battery')
        await self.script('step', package=self.package, action_kind='input', target=self.editor)
        with self.assertRaises(ValueError):
            await self.script('save')
        await self.script('confirm', check=self.result)
        saved = await self.script('save')
        self.inputs.clear()
        return saved['id']

    async def test_agent_records_replays_new_value_and_human_uses_saved_script(self):
        self.setup_phone()
        with patch('asyncio.sleep', new_callable=AsyncMock):
            ident = await self.record()
            record = json.loads((self.c.state_dir/'scripts'/(ident+'.json')).read_text())
            self.assertNotIn('battery', str(record))
            self.assertNotIn('bounds', str(record))
            self.x = 80
            result = await self.script('run', id=ident, keyword='wireless')
            self.assertTrue(result['verified'])
            self.assertIn(result['observation_id'], self.c.observations.records)
            self.assertEqual(self.inputs, [(TAP, {'x':110, 'y':20}), (TYPE, {'text':'wireless'})])
            self.c.queue.invalidate('human takeover')
            self.c.queue.owner = 'human'
            result = await self.c.human_script({'operation':'run','generation':self.c.queue.generation,
                                                'id':ident,'keyword':'new'})
            self.assertEqual(result['matched']['text'], 'new')

    async def test_human_records_and_takeover_discards_draft(self):
        self.setup_phone()
        self.c.queue.owner = 'human'
        async def human(op, **kw):
            return await self.c.human_script({'operation':op,'generation':self.c.queue.generation, **kw})
        with patch('asyncio.sleep', new_callable=AsyncMock):
            await human('begin', name='search', keyword='battery')
            await human('step', package=self.package, action_kind='input', target=self.editor)
            await human('confirm',check=self.result)
            self.assertEqual((await human('save'))['steps'], 1)
            await human('begin', name='old')
            self.c.queue.invalidate('new generation')
            with self.assertRaises(ValueError):
                await human('save')

    async def test_wrong_app_duplicate_and_missing_result_stop_without_repeated_input(self):
        self.setup_phone()
        with patch('asyncio.sleep', new_callable=AsyncMock):
            ident = await self.record()
            self.duplicate = True
            self.assertFalse((await self.script('run', id=ident, keyword='second'))['verified'])
            self.assertFalse(self.inputs)
            self.duplicate = False
            self.package = 'other'
            self.assertFalse((await self.script('run', id=ident, keyword='second'))['verified'])
            self.assertFalse(self.inputs)
            self.package = 'test.settings'
            self.suppress_result = True
            result = await self.script('run', id=ident, keyword='second')
            self.assertEqual((result['verified'], result['stopped_at']), (False, 1))
            self.assertEqual([name for name,_ in self.inputs], [TAP, TYPE])
