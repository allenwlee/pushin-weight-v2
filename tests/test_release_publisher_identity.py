"""Brand writes require publisher identity evidence for the particular offering."""

import pytest

from core import models, publisher_accounts

pytestmark = [pytest.mark.requires_postgres, pytest.mark.django_db(transaction=True)]


def account(identifier, handle, name):
    return models.Account.objects.create(author_id=identifier, handle=handle, display_name=name)


def release(author, text, name, relation, handle=None):
    post = models.Post.objects.create(tweet_id='2126159872026960215', author=author, text=text)
    issuer = {'source_excerpt': text, 'relation': relation, 'observed_name': name}
    if handle:
        issuer['observed_handle'] = handle
    finding = {'issuer_evidence': issuer, 'observed_name': 'Test-Model', 'brand_id': None}
    return post, finding


def profile(author):
    return {'provider': 'x', 'external_identifier': author.author_id, 'handle': author.handle,
            'display_name': author.display_name, 'sources': [
                {'id': 'account:bio', 'text': 'Empowering every robot with a super-brain.'}
            ]}


def test_supported_first_party_registers_one_official_brand():
    existing_companies = set(models.Company.objects.values_list("pk", flat=True))
    author = account('9990001', 'ace_robotics', 'ACE ROBOTICS')
    post, finding = release(author, 'Introducing ACE-ViDiHand2', 'ACE ROBOTICS', 'source_author')
    finding['publisher_profile'] = profile(author)
    resolve = publisher_accounts.resolve_release_publisher
    brand_id = resolve(post=post, finding=finding)
    assert resolve(post=post, finding=finding) == brand_id
    assert models.BrandAccount.objects.get(account=author, role_id='official').brand_id == brand_id
    assert set(models.Company.objects.values_list("pk", flat=True)) == existing_companies


def test_extracting_a_handle_does_not_register_reporter_or_unverified_publisher():
    existing_companies = set(models.Company.objects.values_list("pk", flat=True))
    reporter = account('9990002', 'SouthBrief', 'SouthBrief')
    amini = account('9990003', 'AminiTech', 'Amini')
    post, finding = release(reporter, 'Amini (@AminiTech) released Soma-1X Lite', 'Amini',
                            'attributed_party', 'AminiTech')
    resolve = publisher_accounts.resolve_release_publisher
    assert resolve(post=post, finding=finding) is None
    assert not models.BrandAccount.objects.filter(account__in=(reporter, amini)).exists()
    brand_id = resolve(post=post, finding=finding, verified_account=amini)
    assert resolve(post=post, finding=finding) == brand_id
    assert list(models.BrandAccount.objects.filter(brand_id=brand_id, role_id='official').values_list('account_id', flat=True)) == [amini.pk]
    assert set(models.Company.objects.values_list("pk", flat=True)) == existing_companies


def test_localized_name_reuses_brand_and_conflicting_owners_remain_pending():
    author = account('9990004', 'hunyuan_official', '腾讯混元')
    known = models.Brand.objects.create(nickname='hunyuan', display_name='Hunyuan', display_name_zh_cn='腾讯混元')
    post, finding = release(author, 'We released a new model', '腾讯混元', 'source_author')
    finding['publisher_profile'] = profile(author)
    resolve = publisher_accounts.resolve_release_publisher
    assert resolve(post=post, finding=finding) == known.pk
    role, _ = models.Role.objects.get_or_create(pk='official')
    models.BrandAccount.objects.get_or_create(account=author, brand=known, defaults={'role': role})
    other = models.Brand.objects.create(nickname='other', display_name='Other')
    models.BrandAccount.objects.create(account=author, brand=other, role_id='official')
    assert resolve(post=post, finding=finding) is None
    assert models.Brand.objects.count() == 2


def test_profile_without_ownership_or_suspect_brand_id_stays_pending():
    author = account('9990005', 'reader', 'Reader')
    post, finding = release(author, 'I signed up for Muse', 'Muse', 'source_author')
    suspect = models.Brand.objects.create(nickname='muse', display_name='Muse')
    finding.update(brand_id=suspect.pk, publisher_profile=profile(author))
    assert publisher_accounts.resolve_release_publisher(post=post, finding=finding) is None
    assert not models.BrandAccount.objects.exists()


def test_publisher_registration_and_release_share_account_lock():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from types import SimpleNamespace

    from django.db import connections

    from core.official_company_accounts import register_account

    author = account('9990007', 'ace_robotics', 'ACE ROBOTICS')
    post, finding = release(author, 'Introducing ACE-ViDiHand2', 'ACE ROBOTICS', 'source_author')
    finding['publisher_profile'] = profile(author)
    state = models.OfficialCompanyAccountState.objects.create(
        account=author, status='accepted', evidence_hash='a'*64,
        decision={'organization_name': 'ACE ROBOTICS'},
    )
    start = Barrier(2)

    def run(fn):
        try:
            start.wait(timeout=8)
            return fn()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        registration = executor.submit(run, lambda: register_account(
            state.pk, cfg=SimpleNamespace(registration_enabled=True), preserve_list_intents=True,
            propagate_conflicts=True,
        ))
        product = executor.submit(run, lambda: publisher_accounts.resolve_release_publisher(post=post, finding=finding))
        assert registration.result(timeout=15) == state.pk
        owner = product.result(timeout=15)
    assert models.Brand.objects.filter(display_name='ACE ROBOTICS').count() == 1
    assert models.BrandAccount.objects.get(account=author, role_id='official').brand_id == owner


def test_namesake_profile_does_not_qualify_a_new_brand():
    author = account('9990006', 'personal_reader', 'ACE ROBOTICS')
    post, finding = release(author, 'Introducing ACE-ViDiHand2', 'ACE ROBOTICS', 'source_author')
    finding['publisher_profile'] = profile(author)
    assert publisher_accounts.resolve_release_publisher(post=post, finding=finding) is None
    assert not models.Brand.objects.exists()
    assert not models.BrandAccount.objects.exists()


def test_reporter_mention_cannot_credit_a_reassigned_handle_and_uses_exact_indexes():
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from core.release_publisher_recovery import _saved_originals

    reporter = account("1868991360755539968", "SouthBrief", "SouthBrief")
    current = account("111122223333", "AminiTech", "Different account")
    post, finding = release(reporter, "Amini (@AminiTech) released Soma-1X Lite this week.",
                            "Amini", "attributed_party", "aminitech")
    post.entities = {"user_mentions":[{"name":"Amini","id_str":"1615357145842581505",
                                     "indices":[7,17],"screen_name":"AminiTech"}]}
    from django.utils import timezone
    post.created_at = timezone.now()
    with CaptureQueriesContext(connection) as captured:
        assert publisher_accounts.resolve_release_publisher(post=post, finding=finding, verified_account=current) is None
        assert list(_saved_originals("aminitech", "Soma-1X Lite", post)) == []
    assert not models.BrandAccount.objects.exists()
    queries = [r["sql"] for r in captured.captured_queries]
    assert any('"normalized_handle"' in q and 'WHERE' in q for q in queries)
    assert not any('UPPER("accounts"."handle"' in q or 'UPPER("posts"."author_handle"' in q for q in queries)


def test_reported_weights_reuse_exact_product_and_its_company():
    from core.product_availability_identity import reported_existing_offer

    brand = models.Brand.objects.create(nickname='pc_kimi', display_name='Moonshot Kimi')
    company = models.Company.objects.create(nickname='Moonshot')
    models.BrandCompany.objects.create(brand=brand, company=company)
    product = models.Product.objects.create(brand=brand, display_name='Kimi K3.1 Pro', hf_type='')
    source = 'https://x.com/JunoRelayon/status/2119405957600116873'
    quote = "Moonshot shipped Kimi K3.1 Pro's weights on Nov 4, as promised."
    post = models.Post.objects.create(tweet_id='2119405957600116873', tweet_url=source, text=quote)
    finding = {'observed_name': product.display_name, 'category': 'model-llm', 'novelty': 'new_release',
               'assertions': [{'source_locator': source, 'source_excerpt': quote}]}
    selected, issuer = reported_existing_offer(post, finding)
    assert selected == product and issuer['observed_name'] == 'Moonshot'
    assert issuer['source_excerpt'] == quote and issuer['relation'] == 'attributed_party'
    for text in ('WaveSpeed shipped Kimi K3.1 Pro.', 'Moonshot may have shipped Kimi K3.1 Pro.',
                 'Someone said Moonshot shipped Kimi K3.1 Pro.', "Moonshot shipped Kimi K3.1 Pro-Preview."):
        post.text = text
        finding['assertions'][0]['source_excerpt'] = text
        assert reported_existing_offer(post, finding) is None
    post.text = quote
    finding['assertions'][0]['source_excerpt'] = quote
    models.Product.objects.create(brand=brand, display_name=product.display_name, hf_type='')
    assert reported_existing_offer(post, finding) is None


def test_named_company_and_explicit_product_line_choose_one_existing_brand():
    company = models.Company.objects.create(nickname='SenseTime')
    for key, label in [('pc_chat', 'SenseChat'), ('pc_nova', 'SenseNova')]:
        brand = models.Brand.objects.create(nickname=key, display_name=label)
        models.BrandCompany.objects.create(company=company, brand=brand)
    text = "SenseNova 6.8 Code2Video is here. SenseTime just open-sourced the model."
    reporter = account('11900010', 'Reporter', 'Reporter')
    post, finding = release(reporter, text, 'SenseTime', 'attributed_party')
    finding['observed_name'] = 'SenseNova 6.8 Code2Video'
    assert publisher_accounts.resolve_release_publisher(post=post, finding=finding) == 'pc_nova'
    finding['observed_name'] = 'Code2Video'
    assert publisher_accounts.resolve_release_publisher(post=post, finding=finding) is None


@pytest.mark.parametrize("domain", ["other.example", "openwebui.attacker.example", "openwebui.github.io"])
def test_cited_account_does_not_register_from_unrelated_or_shared_profile_domain(domain):
    reporter = account("87870001", "Reporter", "Reporter")
    publisher = account("1735429419010031616", "OpenWebUI", "Open WebUI")
    post, item = release(reporter, "Open WebUI (@OpenWebUI) launched Test-Model.", "Open WebUI",
                         "attributed_party", "OpenWebUI")
    models.Post.objects.create(tweet_id="2125641509727019243", author=publisher,
                               author_profile_bio={"entities": {"url": {"urls": [{"expanded_url": f"https://{domain}"}]}}})
    assert publisher_accounts.resolve_release_publisher(post=post, finding=item) is None
    assert not models.BrandAccount.objects.filter(account=publisher).exists()


def test_real_profile_and_domain_do_not_credit_an_integration_as_issuer():
    reporter = account("87870001", "Reporter", "Reporter")
    publisher = account("1735429419010031616", "OpenWebUI", "Open WebUI")
    post, item = release(reporter, "Test-Model, released by Another Lab, now works with Open WebUI (@OpenWebUI).",
                         "Open WebUI", "attributed_party", "OpenWebUI")
    models.Post.objects.create(tweet_id="2125641509727019243", author=publisher,
                               author_profile_bio={"entities": {"url": {"urls": [{"expanded_url": "https://openwebui.com"}]}}})
    assert publisher_accounts.resolve_release_publisher(post=post, finding=item) is None
    assert not models.BrandAccount.objects.filter(account=publisher).exists()
