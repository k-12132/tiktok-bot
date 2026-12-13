import json
import unittest
from public_photos import photo_urls, allowed

def page(data):
    return '<script type="application/json">'+json.dumps(data)+'</script>'

class PublicPhotosTests(unittest.TestCase):
    def test_tiktok_order(self):
        a,b = 'https://a.tiktokcdn.com/a.jpg','https://a.tiktokcdn.com/b.jpg'
        post = {'id':'123','imagePost':{'images':[{'imageURL':{'urlList':[u]}} for u in (a,b)]}}
        self.assertEqual(photo_urls(page(post),'https://www.tiktok.com/@test/photo/123','TikTok'),[a,b])
        self.assertEqual(photo_urls(page(post),'https://www.tiktok.com/@test/photo/456','TikTok'),[])
    def test_instagram_single(self):
        url='https://a.cdninstagram.com/a.jpg'
        post={'shortcode':'abc','is_video':False,'display_url':url}
        self.assertEqual(photo_urls(page(post),'https://www.instagram.com/p/abc/','Instagram'),[url])
    def test_carousel_excludes_video_cover(self):
        a,b='https://a.cdninstagram.com/a.jpg','https://a.cdninstagram.com/b.jpg'
        post={'shortcode':'abc','edge_sidecar_to_children':{'edges':[{'node':{'display_url':a}},{'node':{'display_url':b,'is_video':True}}]}}
        self.assertEqual(photo_urls(page(post),'https://www.instagram.com/p/abc/','Instagram'),[a])
    def test_video_not_photo(self):
        post={'shortcode':'abc','is_video':True,'display_url':'https://a.cdninstagram.com/a.jpg'}
        self.assertEqual(photo_urls(page(post),'https://www.instagram.com/p/abc/','Instagram'),[])
    def test_reject_external_hosts(self):
        self.assertFalse(allowed('https://tiktokcdn.com.evil.example/a.jpg','TikTok',True))
        self.assertFalse(allowed('https://127.0.0.1/a.jpg','Instagram',True))
        self.assertFalse(allowed('https://a.cdninstagram.com/a.jpg','Instagram'))
