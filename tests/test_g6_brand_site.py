"""AK-44 brand site: good build passes; deliberately broken input is caught."""
import json
import os
import shutil
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "agents"))
import g6_brand_site as S  # noqa: E402

BASE = "https://kettleandcrayon.test-sub.workers.dev"


class BrandSite(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = os.path.join(self.tmp, "site")
        shutil.copytree(S.SITE_SRC, self.src)
        self.root = os.path.join(self.tmp, "root")      # empty: no G6 ledger
        # The live checkout's books.json changes as the business runs (the Amazon link is filled
        # in when a book goes live; a free page may be added). Tests start from the same neutral
        # state everywhere: not on sale yet, no free page.
        bp = os.path.join(self.src, "books.json")
        with open(bp, encoding="utf-8") as fh:
            doc = json.load(fh)
        for b in doc["books"]:
            b["amazon_url"] = None
            b.pop("free_page", None)
        with open(bp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)
        shutil.rmtree(os.path.join(self.src, "static", "free"), ignore_errors=True)
        os.makedirs(self.root)
        self.out = os.path.join(self.tmp, "out")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def books(self, fn):
        p = os.path.join(self.src, "books.json")
        d = json.load(open(p, encoding="utf-8"))
        fn(d["books"][0])
        json.dump(d, open(p, "w", encoding="utf-8"))

    def build(self, env=None):
        S.build(self.out, BASE, env or {}, root=self.root, src=self.src)
        return S.check(self.out, BASE, env or {}, src=self.src)

    @unittest.skip("needs private files that are not in this copy")
    def test_good_build_passes_and_has_no_buy_link(self):
        self.assertEqual(self.build(), [])
        page = open(os.path.join(self.out, "books", "cottagecore-kitchen", "index.html"), encoding="utf-8").read()
        self.assertNotIn("amazon.", page.lower().replace("to amazon.", ""))
        self.assertIn("Coming soon", page)
        self.assertIn('href="../../privacy/"', page)
        self.assertIn('href="../../terms/"', page)
        self.assertIn('href="https://www.pinterest.com/kettleandcrayonco/"', page)
        for rel in ("index.html", "about/index.html", "contact/index.html", "404.html", "feed.xml", "favicon.svg", "privacy/index.html", "terms/index.html"):
            self.assertTrue(os.path.isfile(os.path.join(self.out, *rel.split("/"))), rel)

    @unittest.skip("needs private files that are not in this copy")
    def test_pinterest_tag_in_head_when_set(self):
        self.assertEqual(self.build({"PINTEREST_SITE_VERIFY": "abc123"}), [])
        head = open(os.path.join(self.out, "index.html"), encoding="utf-8").read().split("</head>")[0]
        self.assertIn('<meta name="p:domain_verify" content="abc123">', head)

    @unittest.skip("needs private files that are not in this copy")
    def test_placeholder_tag_not_emitted(self):
        self.build({"PINTEREST_SITE_VERIFY": "<paste>"})
        self.assertNotIn("p:domain_verify", open(os.path.join(self.out, "index.html"), encoding="utf-8").read())

    @unittest.skip("needs private files that are not in this copy")
    def test_buy_link_appears_once_url_set(self):
        S.set_amazon_url("cottagecore-kitchen", "https://www.amazon.com/dp/B000TEST", src=self.src)
        self.assertEqual(self.build(), [])
        page = open(os.path.join(self.out, "books", "cottagecore-kitchen", "index.html"), encoding="utf-8").read()
        self.assertIn('href="https://www.amazon.com/dp/B000TEST"', page)

    def test_bad_amazon_url_refused(self):
        for bad in ("http://www.amazon.com/x", "https://evil.example/amazon.com", 'https://www.amazon.com/"><script>'):
            with self.assertRaises(S.SiteError):
                S.set_amazon_url("cottagecore-kitchen", bad, src=self.src)

    @unittest.skip("needs private files that are not in this copy")
    def test_medical_claim_caught(self):
        self.books(lambda b: b["blurb"].append("Coloring reduces anxiety and is therapeutic."))
        self.assertTrue(any("medical wording" in p for p in self.build()))

    @unittest.skip("needs private files that are not in this copy")
    def test_medical_claim_in_feed_caught(self):
        self.books(lambda b: b["intro_pin"].update(text="Great stress relief for your evenings."))
        self.assertTrue(any("feed.xml: medical" in p for p in self.build()))

    def test_missing_alt_refused(self):
        self.books(lambda b: b["samples"][0].update(alt=""))
        with self.assertRaises(S.SiteError):
            self.build()

    def test_missing_image_refused(self):
        self.books(lambda b: b["samples"][0].update(src="img/nope.jpg"))
        with self.assertRaises(S.SiteError):
            self.build()

    def test_bad_slug_refused(self):
        self.books(lambda b: b.update(slug="../evil"))
        with self.assertRaises(S.SiteError):
            self.build()

    @unittest.skip("needs private files that are not in this copy")
    def test_feed_link_off_site_caught(self):
        self.assertEqual(self.build(), [])
        p = os.path.join(self.out, "feed.xml")
        t = open(p, encoding="utf-8").read().replace(BASE + "/books/", "https://other.example/books/")
        open(p, "w", encoding="utf-8").write(t)
        self.assertTrue(any("not on the claimed site" in x for x in S.check(self.out, BASE, {}, src=self.src)))

    @unittest.skip("needs private files that are not in this copy")
    def test_broken_feed_xml_caught(self):
        self.build()
        open(os.path.join(self.out, "feed.xml"), "w").write("<rss><channel>")
        self.assertTrue(any("not valid XML" in x for x in S.check(self.out, BASE, {}, src=self.src)))

    @unittest.skip("needs private files that are not in this copy")
    def test_amazon_link_without_url_caught(self):
        self.build()
        p = os.path.join(self.out, "about", "index.html")
        open(p, "a", encoding="utf-8").write('<a href="https://www.amazon.com/dp/X">buy</a>')
        self.assertTrue(any("Amazon link" in x for x in S.check(self.out, BASE, {}, src=self.src)))

    def test_corrupt_g6_ledger_refuses_build(self):
        os.makedirs(os.path.join(self.root, "data", "g6"))
        open(os.path.join(self.root, "data", "g6", "post_ledger.jsonl"), "w").write("{not json\n")
        with self.assertRaises(S.SiteError):
            self.build()

    @unittest.skip("needs private files that are not in this copy")
    def test_tiktok_callback_page_built_and_passes_checks(self):
        S.build(self.out, BASE, {}, root=self.root, src=self.src)
        with open(os.path.join(self.out, "tiktok", "callback", "index.html"), encoding="utf-8") as fh:
            t = fh.read()
        self.assertIn("127.0.0.1:", t)
        self.assertIn("noindex", t)
        self.assertEqual([p for p in S.check(self.out, BASE, {}, src=self.src) if "tiktok" in p], [])
        with open(os.path.join(self.out, "sitemap.xml"), encoding="utf-8") as fh:
            self.assertNotIn("tiktok", fh.read())

    # ---- AK-72: the free printable page
    def art(self):
        from PIL import Image, ImageDraw
        p = os.path.join(self.tmp, "art.png")
        im = Image.new("L", (900, 1200), 255)
        ImageDraw.Draw(im).rectangle([60, 60, 840, 1140], outline=0, width=10)
        im.save(p)
        return p

    @unittest.skip("needs private files that are not in this copy")
    def test_no_free_page_means_no_free_page_anywhere(self):
        self.assertEqual(self.build(), [])
        self.assertFalse(os.path.exists(os.path.join(self.out, "free")))
        page = open(os.path.join(self.out, "books", "cottagecore-kitchen", "index.html"), encoding="utf-8").read()
        self.assertNotIn("free/cottagecore-kitchen/", page)

    @unittest.skip("needs private files that are not in this copy")
    def test_free_page_made_built_linked_and_passes_checks(self):
        fp = S.make_free_page("cottagecore-kitchen", self.art(), "Lemon curd jars cooling on a marble slab.",
                              src=self.src)
        pdf = os.path.join(self.src, "static", fp["pdf"])
        self.assertEqual(open(pdf, "rb").read(5), b"%PDF-")
        self.assertEqual(self.build(), [])
        html = open(os.path.join(self.out, "free", "cottagecore-kitchen", "index.html"), encoding="utf-8").read()
        self.assertIn("Download the free page (PDF)", html)
        self.assertIn("Lemon curd jars cooling on a marble slab", html)
        self.assertIn('href="../../books/cottagecore-kitchen/"', html)
        self.assertIn("AI image model", html)                      # the honesty note stays on the page
        self.assertNotIn("amazon.", html.lower().replace("to amazon.", ""))   # no buy link before the URL is set
        self.assertTrue(os.path.isfile(os.path.join(self.out, *fp["pdf"].split("/"))))
        book = open(os.path.join(self.out, "books", "cottagecore-kitchen", "index.html"), encoding="utf-8").read()
        self.assertIn('href="../../free/cottagecore-kitchen/"', book)
        self.assertIn("/free/cottagecore-kitchen/", open(os.path.join(self.out, "sitemap.xml"), encoding="utf-8").read())

    @unittest.skip("needs private files that are not in this copy")
    def test_free_page_for_a_live_book_has_the_buy_link_and_passes_checks(self):
        S.set_amazon_url("cottagecore-kitchen", "https://www.amazon.com/dp/B0HRDMV7R6", src=self.src)
        S.make_free_page("cottagecore-kitchen", self.art(), "A gingerbread cottage", src=self.src)
        self.assertEqual(self.build(), [])
        html = open(os.path.join(self.out, "free", "cottagecore-kitchen", "index.html"), encoding="utf-8").read()
        self.assertIn('href="https://www.amazon.com/dp/B0HRDMV7R6"', html)
        self.assertNotIn("Coming soon", html)
        self.assertEqual(html.count("Buy on Amazon"), 1)

    def test_free_page_broken_input_refused(self):
        art = self.art()
        junk = os.path.join(self.tmp, "junk.png")
        open(junk, "w").write("not an image")
        for args in (("no-such-book", art, "x"), ("cottagecore-kitchen", os.path.join(self.tmp, "gone.png"), "x"),
                     ("cottagecore-kitchen", junk, "x"),
                     ("cottagecore-kitchen", art, "A page that reduces anxiety")):
            with self.assertRaises(S.SiteError, msg=args):
                S.make_free_page(*args, src=self.src)
        self.assertNotIn("free_page", json.load(open(os.path.join(self.src, "books.json"), encoding="utf-8"))["books"][0])

    def test_free_page_record_without_its_files_refuses_the_build(self):
        for bad in ("yes", {"pdf": "free/x.pdf"}, {"pdf": "../secret.pdf", "preview": {"src": "a", "alt": "a"}},
                    {"pdf": "free/gone.pdf", "preview": {"src": "free/gone.jpg", "alt": "a", "w": 1, "h": 1}},
                    {"pdf": "free/x.pdf", "preview": {"src": "img/cottagecore-kitchen/cover.jpg"}}):
            self.books(lambda b, bad=bad: b.__setitem__("free_page", bad))
            with self.assertRaises(S.SiteError, msg=bad):
                self.build()

    def test_http_base_refused(self):
        with self.assertRaises(S.SiteError):
            S.build(self.out, "http://x.workers.dev", {}, root=self.root, src=self.src)

    def test_site_base_from_subdomain_and_error(self):
        env = {"CF_ACCOUNT_ID": "acct", "CF_API_TOKEN": "tok"}

        class R:
            def __init__(self, body): self.body = body
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps(self.body).encode()
        ok = lambda req, timeout=0: R({"success": True, "result": {"subdomain": "owner"}})  # noqa: E731
        self.assertEqual(S.site_base(env, ok), "https://www.kettleandcrayon.com")
        self.assertEqual(S.site_base(env, ok, workers_dev=True), "https://www.owner.workers.dev")
        no = lambda req, timeout=0: R({"success": False, "errors": [{"code": 10000}]})  # noqa: E731
        with self.assertRaises(S.SiteError):
            S.site_base(env, no, workers_dev=True)
        self.assertEqual(S.site_base({"BRAND_SITE_URL": BASE + "/"}), BASE)

    def test_deploy_redacts_token_on_failure(self):
        env = {"CF_ACCOUNT_ID": "acct", "CF_API_TOKEN": "SECRET-TOKEN"}
        run = lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="auth failed SECRET-TOKEN")  # noqa: E731
        with self.assertRaises(S.SiteError) as cm:
            S.deploy(self.out, env, runner=run)
        self.assertNotIn("SECRET-TOKEN", str(cm.exception))
        run_ok = lambda *a, **k: SimpleNamespace(returncode=0, stdout="Deployed https://www.owner.workers.dev", stderr="")  # noqa: E731
        self.assertEqual(S.deploy(self.out, env, runner=run_ok), "https://www.owner.workers.dev")

    # ---- AK-96: a site that sells (cover, price, buy first; free page next; boldest samples; real cover)
    def live(self):
        S.set_amazon_url("cottagecore-kitchen", "https://www.amazon.com/dp/B0HRDMV7R6", src=self.src)

    def read(self, rel):
        with open(os.path.join(self.out, *rel.split("/")), encoding="utf-8") as fh:
            return fh.read()

    @unittest.skip("needs private files that are not in this copy")
    def test_live_book_first_screen_has_cover_price_and_buy(self):
        self.live()
        S.make_free_page("cottagecore-kitchen", self.art(), "A gingerbread cottage", src=self.src)
        self.assertEqual(self.build(), [])
        for rel in ("index.html", "books/cottagecore-kitchen/index.html"):
            t = self.read(rel)
            hero = S.first_section(t)
            for need in ('class="buy"', "cover.jpg", "$9.99", "Buy on Amazon", "https://www.amazon.com/dp/B0HRDMV7R6"):
                self.assertIn(need, hero, (rel, need))
            self.assertLess(t.find("free/cottagecore-kitchen/"), t.find('class="peek"'), rel)
            self.assertNotIn("50 Bold", t)

    @unittest.skip("needs private files that are not in this copy")
    def test_not_yet_live_book_shows_no_price(self):
        self.assertEqual(self.build(), [])
        t = self.read("books/cottagecore-kitchen/index.html")
        self.assertNotIn("$9.99", t)
        self.assertIn("Coming soon", t)

    @unittest.skip("needs private files that are not in this copy")
    def test_broken_hero_caught(self):
        self.live()
        self.assertEqual(self.build(), [])
        p = os.path.join(self.out, "books", "cottagecore-kitchen", "index.html")
        good = open(p, encoding="utf-8").read()
        intro = '<section class="intro"><p>Hello</p></section><section class="buy">'
        for bad, why in ((good.replace('<section class="buy">', intro, 1), "cover"),
                         (good.replace("$9.99", "", 1), "price"),
                         (good.replace("Buy on Amazon", "Amazon", 1), "buy button")):
            open(p, "w", encoding="utf-8").write(bad)
            self.assertTrue(any(why in x for x in S.check(self.out, BASE, {}, src=self.src)), why)

    @unittest.skip("needs private files that are not in this copy")
    def test_free_page_after_samples_caught(self):
        self.live()
        S.make_free_page("cottagecore-kitchen", self.art(), "A gingerbread cottage", src=self.src)
        self.assertEqual(self.build(), [])
        p = os.path.join(self.out, "books", "cottagecore-kitchen", "index.html")
        t = open(p, encoding="utf-8").read()
        a = t.find('<section class="free">')
        free = t[a:t.find("</section>", a) + len("</section>")]
        open(p, "w", encoding="utf-8").write(t.replace(free, "").replace("</main>", free + "</main>"))
        self.assertTrue(any("free page must come before" in x for x in S.check(self.out, BASE, {}, src=self.src)))

    def test_live_book_without_price_refused(self):
        self.live()
        for bad in (None, "9.99", "$9.9", "<b>$9.99</b>"):
            self.books(lambda b, bad=bad: b.__setitem__("price", bad))
            with self.assertRaises(S.SiteError, msg=bad):
                self.build()

    @unittest.skip("needs private files that are not in this copy")
    def test_thin_line_sample_caught(self):
        from PIL import Image, ImageDraw
        im = Image.new("L", (800, 1067), 255)
        d = ImageDraw.Draw(im)
        for i in range(40, 760, 24):          # many hairlines: the fiddly look we promise not to sell
            d.line([(i, 40), (i, 1020)], fill=0, width=1)
        im.save(os.path.join(self.src, "static", "img", "cottagecore-kitchen", "page-2.jpg"))
        self.assertTrue(any("page-2.jpg: lines too thin" in x for x in self.build()))

    def test_stroke_width_ranks_bold_above_thin(self):
        from PIL import Image, ImageDraw
        paths = []
        for w in (2, 12):
            im = Image.new("L", (750, 1000), 255)
            ImageDraw.Draw(im).ellipse([100, 100, 650, 900], outline=0, width=w)
            paths.append(os.path.join(self.tmp, f"s{w}.png"))
            im.save(paths[-1])
        thin, bold = (S.stroke_width(p) for p in paths)
        self.assertGreater(bold, thin * 3)
        junk = os.path.join(self.tmp, "junk.png")
        open(junk, "w").write("nope")
        with self.assertRaises(S.SiteError):
            S.stroke_width(junk)

    def test_pick_samples_takes_the_boldest_and_refuses_bad_input(self):
        from PIL import Image, ImageDraw
        art = os.path.join(self.tmp, "book", "final-art")
        os.makedirs(art)
        for i, w in enumerate((2, 14, 4, 10, 3), 1):
            im = Image.new("L", (600, 800), 255)
            ImageDraw.Draw(im).ellipse([60, 60, 540, 740], outline=0, width=w)
            im.save(os.path.join(art, f"{i:03d}-{i:03d}-a-round-teapot-number-{i}.png"))
        with open(os.path.join(self.tmp, "book", "scenes.txt"), "w", encoding="utf-8") as fh:
            fh.write("# header\n" + "".join(
                f"a round teapot, number {i}, with a small tabby cat sitting somewhere in the scene\n"
                for i in range(1, 6)))
        got = S.pick_samples("cottagecore-kitchen", art, 2, src=self.src)
        self.assertEqual([g["alt"] for g in got], ["Line-art page: a round teapot, number 2, with a tabby cat.",
                                                   "Line-art page: a round teapot, number 4, with a tabby cat."])
        self.assertGreater(got[0]["stroke"], got[1]["stroke"])
        for args in (("no-such-book", art, 2), ("cottagecore-kitchen", os.path.join(self.tmp, "gone"), 2),
                     ("cottagecore-kitchen", art, 9)):
            with self.assertRaises(S.SiteError, msg=args):
                S.pick_samples(*args, src=self.src)

    @unittest.skip("needs private files that are not in this copy")
    def test_cover_not_from_published_file_caught(self):
        cover = os.path.join(self.src, "static", "img", "cottagecore-kitchen", "cover.jpg")
        shutil.copyfile(os.path.join(self.src, "static", "img", "cottagecore-kitchen", "page-1.jpg"), cover)
        self.assertTrue(any("not made from the published cover" in x for x in self.build()))

    @unittest.skip("needs private files that are not in this copy")
    def test_published_cover_changed_or_missing_caught(self):
        self.books(lambda b: b["cover"].__setitem__("source_sha256", "0" * 64))
        self.assertTrue(any("published cover changed" in x for x in self.build()))
        self.books(lambda b: b["cover"].__setitem__("source", "out/no-such/cover.png"))
        self.assertTrue(any("not found" in x for x in self.build()))
        self.books(lambda b: b["cover"].pop("source"))
        self.assertTrue(any("run sync-cover" in x for x in self.build()))

    def test_sync_cover_refuses_bad_input(self):
        for args in (("no-such-book", "out/cottagecore-kitchen/cover/cover-final-option-C.png"),
                     ("cottagecore-kitchen", "out/nope.png"), ("cottagecore-kitchen", "../../etc/passwd"),
                     ("cottagecore-kitchen", "C:/Windows/win.ini")):
            with self.assertRaises(S.SiteError, msg=args):
                S.sync_cover(*args, src=self.src)

    @unittest.skip("needs private files that are not in this copy")
    def test_signup_default_is_an_email_link_and_kit_form_when_set(self):
        self.assertEqual(self.build(), [])
        t = self.read("books/cottagecore-kitchen/index.html")
        self.assertIn('href="mailto:brand@example.com?subject=', t)
        self.assertNotIn("<form", t)
        p = os.path.join(self.src, "books.json")
        d = json.load(open(p, encoding="utf-8"))
        d["signup"] = {"provider": "kit", "form_action": "https://app.kit.com/forms/1234567/subscriptions"}
        json.dump(d, open(p, "w", encoding="utf-8"))
        self.assertEqual(self.build(), [])
        t = self.read("books/cottagecore-kitchen/index.html")
        self.assertIn('<form action="https://app.kit.com/forms/1234567/subscriptions" method="post">', t)
        self.assertIn('name="email_address"', t)
        self.assertIn("Kit (kit.com)", self.read("privacy/index.html"))

    def test_bad_signup_and_maker_refused(self):
        p = os.path.join(self.src, "books.json")
        base = json.load(open(p, encoding="utf-8"))
        for key, bad in (("signup", {"provider": "mailchimp"}),
                         ("signup", {"provider": "kit", "form_action": "https://evil.example/forms/1/subscriptions"}),
                         ("signup", {"provider": "kit"}),
                         ("maker", "just a string"), ("maker", ["", "x"]),
                         ("maker", ["Coloring that reduces anxiety."])):
            d = json.loads(json.dumps(base))
            d[key] = bad
            json.dump(d, open(p, "w", encoding="utf-8"))
            with self.assertRaises(S.SiteError, msg=(key, bad)):
                self.build()

    @unittest.skip("needs private files that are not in this copy")
    def test_reviews_only_real_and_sourced(self):
        self.live()
        good = {"quote": "Lovely thick lines.", "who": "J.",
                "source_url": "https://www.amazon.com/gp/customer-reviews/R1"}
        self.books(lambda b: b.__setitem__("reviews", [good]))
        self.assertEqual(self.build(), [])
        self.assertIn("Lovely thick lines.", self.read("books/cottagecore-kitchen/index.html"))
        for bad in ({"quote": "Great", "who": "Me"}, {**good, "source_url": "https://myblog.example/r"},
                    {**good, "quote": ""}, {**good, "quote": "x" * 401}, "five stars",
                    {**good, "quote": "So therapeutic"}):
            self.books(lambda b, bad=bad: b.__setitem__("reviews", [bad]))
            with self.assertRaises(S.SiteError, msg=bad):
                self.build()

    @unittest.skip("needs private files that are not in this copy")
    def test_printed_book_photos_shown_only_when_real_files(self):
        self.assertNotIn('The printed book', (self.build() or self.read('books/cottagecore-kitchen/index.html')))
        ph = {'src': 'img/cottagecore-kitchen/page-1.jpg', 'w': 800, 'h': 1067, 'alt': 'The printed book on a table'}
        self.books(lambda b: b.__setitem__('photos', [ph]))
        self.assertEqual(self.build(), [])
        self.assertIn('The printed book', self.read('books/cottagecore-kitchen/index.html'))
        for bad in ({**ph, 'src': 'img/cottagecore-kitchen/gone.jpg'}, {**ph, 'alt': ''}):
            self.books(lambda b, bad=bad: b.__setitem__('photos', [bad]))
            with self.assertRaises(S.SiteError, msg=bad):
                self.build()

    def test_no_books_refused(self):
        p = os.path.join(self.src, "books.json")
        d = json.load(open(p, encoding="utf-8"))
        d["books"] = []
        json.dump(d, open(p, "w", encoding="utf-8"))
        with self.assertRaises(S.SiteError):
            self.build()


if __name__ == "__main__":
    unittest.main()

