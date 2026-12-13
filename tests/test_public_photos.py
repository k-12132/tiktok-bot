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

    def test_alternate_tiktok_metadata(self):
        url='https://a.tiktokcdn.com/a.jpg'
        post={'aweme_id':'123','image_post_info':{'images':[{'display_image':{'url_list':[url]}}]}}
        self.assertEqual(photo_urls(page(post),'https://www.tiktok.com/@test/photo/123','TikTok'),[url])

    def test_shortlink_resolved_photo_unavailable(self):
        from unittest.mock import patch
        from public_photos import download_public_photos, PhotoUnavailable
        with patch('public_photos.fetch', return_value=('https://www.tiktok.com/@test/photo/123','text/html',b'<html></html>')):
            with self.assertRaises(PhotoUnavailable):
                download_public_photos('https://vt.tiktok.com/example/','TikTok',None)

    def test_gallery_fallback_excludes_unrelated_images(self):
        from public_photos import gallery_urls
        a='https://a.tiktokcdn.com/a.jpg'
        html='<img src="https://a.tiktokcdn.com/avatar.jpg"><div data-e2e="photo-carousel"><img src="'+a+'"><img src="https://evil.example/a.jpg"></div>'
        self.assertEqual(gallery_urls(html,'https://www.tiktok.com/@test/photo/123'),[a])
        self.assertEqual(gallery_urls(html,'https://www.tiktok.com/@test/video/123'),[])

    def test_gallery_rejects_multiple_groups(self):
        from public_photos import gallery_urls
        html='<div data-e2e="photo-carousel"><img src="https://a.tiktokcdn.com/a.jpg"></div><div data-e2e="photo-carousel"><img src="https://a.tiktokcdn.com/b.jpg"></div>'
        self.assertEqual(gallery_urls(html,'https://www.tiktok.com/@test/photo/123'),[])
