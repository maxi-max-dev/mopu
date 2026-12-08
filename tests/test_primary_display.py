import time
import unittest
from unittest.mock import AsyncMock,Mock
from mopu.primary_display import run, physical_id
from mopu.targets import resolve_target

class PrimaryDisplayTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.device=Mock()
        self.device._primary_bridge_ready=True
        self.device.width,self.device.height=720,1600
        self.device.observed_at=time.monotonic()
        self.device.observed_generation=3
        self.device.publish_action=AsyncMock()
        self.device.shell=AsyncMock()
        self.guard=Mock()

    async def test_reader_refuses_nonprimary_response(self):
        self.device.shell.return_value='Result: Bundle[{result={"display":4,"nodes":[]}}]'
        with self.assertRaisesRegex(RuntimeError,'显示 0'):
            await run(self.device,'mobile_list_elements_on_screen',{},3,self.guard,'test')

    async def test_primary_tree_keeps_target_coordinates(self):
        self.device.shell.return_value='Result: Bundle[{result={"display":0,"nodes":[{"visible":true,"enabled":true,"text":"职位","class":"android.widget.Button","bounds":[10,24,40,50]}]}}]'
        r=await run(self.device,'mobile_list_elements_on_screen',{},3,self.guard,'test')
        self.assertEqual(resolve_target(r['content'],{'text':'职位'})[0],{'x':25,'y':37})

    async def test_click_and_text_pin_different_transports_to_primary(self):
        for name,args in [('mobile_click_on_screen_at_coordinates',{'x':21,'y':25}),('mobile_type_keys',{'text':'测试'})]:
            self.device.observed_at=time.monotonic()
            self.device.shell.side_effect=['Result: Bundle[{result={"display":0,"width":720,"height":1600}}]',
                                          'Result: Bundle[{result={"display":0,"dispatched":true}}]' if 'type' in name else '']
            await run(self.device,name,args,3,self.guard,'test')
            call=self.device.shell.await_args.args
            if 'type' in name:self.assertIn('primary_text',call)
            else:self.assertEqual(call,('input','-d','0','tap','21','25'))

    def test_screenshot_uses_logical_primary_not_connector_number(self):
        dump = ('mBaseDisplayInfo=DisplayInfo{"external", displayId 7, uniqueId "local:14"}\n'
                'mBaseDisplayInfo=DisplayInfo{"internal", displayId 0, uniqueId "local:99"}')
        self.assertEqual(physical_id(dump), '99')
        with self.assertRaises(RuntimeError):
            physical_id(dump.replace('displayId 0','displayId 9'))
