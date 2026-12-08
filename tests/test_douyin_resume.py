import tempfile
import unittest
from hashlib import sha256
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image
from mopu.douyin_preview import PLUGIN
from mopu.douyin_resume import field_value, match_photos, needs_input
from mopu.multiscreen_publish import PublishScreen


class DouyinResumeTests(unittest.IsolatedAsyncioTestCase):
    async def test_reopen_same_display_preserves_existing_task(self):
        component = 'com.ss.android.ugc.aweme/.Main'
        screen = Mock(route='douyin',display=9, primary_package=None, check_primary_unchanged=AsyncMock())
        screen.spec = {'package':'com.ss.android.ugc.aweme'}
        screen.c.device.shell = AsyncMock(return_value='Display: mDisplayId=0\n mCurrentFocus=Window{42 u0 launcher/.Home}')
        screen.b.adb = AsyncMock(return_value='Display #0\nDisplay #9\n  Activity '+component)
        screen.tree = AsyncMock(return_value={'nodes':[dict(package=component.split('/')[0],visible=True)]})
        await PublishScreen.launch(screen,component)
        self.assertEqual(screen.b.adb.await_count,1)
        screen.tree.return_value={'nodes':[]}
        with self.assertRaises(PermissionError):
            await PublishScreen.launch(screen,component)
        screen.b.adb.return_value='Display #0\n Activity '+component+'\nDisplay #9\n'
        with self.assertRaises(PermissionError):
            await PublishScreen.launch(screen,component)
        self.assertTrue(all(c.args[:3]==('shell','dumpsys','activity') for c in screen.b.adb.await_args_list))

    async def test_single_cold_launch_omits_multiple_task(self):
        screen = Mock(route='douyin',display=9, primary_package=None, check_primary_unchanged=AsyncMock())
        screen.spec = {'package':'com.ss.android.ugc.aweme'}
        screen.c.device.shell = AsyncMock(return_value='Display: mDisplayId=0\n mCurrentFocus=Window{42 u0 launcher/.Home}')
        with tempfile.TemporaryDirectory() as tmp:
            screen.b.folder = Path(tmp)
            screen.b.adb = AsyncMock(side_effect=['Display #0\nDisplay #9\n','Starting'])
            with patch('asyncio.sleep',new_callable=AsyncMock):
                await PublishScreen.launch(screen,'com.ss.android.ugc.aweme/.Main')
            self.assertIn('0x10000000',screen.b.adb.await_args.args)
            self.assertNotIn('0x18000000',screen.b.adb.await_args.args)

    def test_order_asset_hash_and_ambiguity(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows=[]
            frame=Image.new('RGB',(200,100))
            for i,color in enumerate(('red','blue')):
                p=Path(tmp)/f'{i}.png'
                img=Image.new('RGB',(130,150),color)
                img.save(p)
                rows.append(dict(path=str(p),sha256=sha256(p.read_bytes()).hexdigest()))
                frame.paste(img.resize((100,100)),(i*100,0))
            boxes=[(0,0,100,100),(100,0,100,100)]
            match_photos(frame,boxes,{'images':rows})
            for other in (rows[::-1],rows[:1],rows[:1]*2,[dict(rows[0],sha256='bad'),rows[1]]):
                with self.assertRaises(ValueError):
                    match_photos(frame,boxes,{'images':other})

    def test_fields_require_a_unique_real_editor(self):
        line=f'EditText text="人工修改" id="{PLUGIN}et_title_editor" at=0,0 size=100x50'
        self.assertEqual(field_value([dict(type='text',text=line)],'title'),'人工修改')
        for rows in ('',line+'\n'+line,line.replace('EditText','TextView')):
            with self.assertRaises(ValueError):
                field_value([dict(type='text',text=rows)],'title')

    def test_only_unwritten_empty_fields_can_be_filled(self):
        self.assertTrue(needs_input('title','添加标题','定稿',{}))
        self.assertTrue(needs_input('body','','定稿',{}))
        for prior in ('verified','attempting'):
            self.assertFalse(needs_input('title','定稿','定稿',{'title':prior}))
            with self.assertRaises(ValueError):
                needs_input('title','','定稿',{'title':prior})
        with self.assertRaises(ValueError):
            needs_input('body','我改的','定稿',{})
