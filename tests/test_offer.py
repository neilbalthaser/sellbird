"""Designing the first-email offer: suggestions, a preview, saving it."""

from types import SimpleNamespace

import pytest
import yaml

from sellbird.offer import save_offer, suggest_offers


def _config():
    return SimpleNamespace(
        product=SimpleNamespace(name="Brightline", description="Dental websites", pricing="$6,500",
                                key_benefits=["Online booking"], offer=SimpleNamespace(entry="", entry_ideas=[])),
        icp=SimpleNamespace(titles=["Practice owner"], industries=["Dental"], company_size="1-20"))


class Brain:
    def __init__(self, answer):
        self.answer, self.prompts = answer, []

    async def think_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.answer


@pytest.mark.asyncio
async def test_suggestions_come_with_their_finding_and_why():
    brain = Brain([{"offer": "a homepage mockup with booking", "finding": "no online booking", "why": "they see it"},
                   {"offer": ""}, "junk"])
    ideas = await suggest_offers(brain, _config())
    assert ideas == [{"offer": "a homepage mockup with booking", "finding": "no online booking", "why": "they see it"}]
    assert "never a discount" in brain.prompts[0] and "Dental websites" in brain.prompts[0]


@pytest.mark.asyncio
async def test_suggestions_survive_a_wrapped_answer():
    ideas = await suggest_offers(Brain({"offers": [{"offer": "a ranking report"}]}), _config())
    assert [i["offer"] for i in ideas] == ["a ranking report"]


def test_saving_writes_the_offer_and_keeps_everything_else(tmp_path):
    f = tmp_path / "sellbird.local.yaml"
    f.write_text("persona:\n  name: Maya\nproduct:\n  name: Brightline\n  offer:\n    goal: book_call\n")
    save_offer(f, "  a written plan   for page one ", ["a plan", "", "a mockup"])
    data = yaml.safe_load(f.read_text())
    assert data["product"]["offer"] == {"goal": "book_call", "entry": "a written plan for page one",
                                        "entry_ideas": ["a plan", "a mockup"]}
    assert data["persona"]["name"] == "Maya"
    assert (tmp_path / "sellbird.local.yaml.bak").read_text().startswith("persona:")


def test_long_offer_preserved_and_overflow_rejected_loudly(tmp_path):
    from sellbird.offer import MAX_OFFER_CHARS

    f = tmp_path / "sellbird.local.yaml"
    f.write_text("product:\n  name: Brightline\n")
    long_offer = "A" * 450  # Previously silently chopped at 300 chars
    save_offer(f, long_offer)
    data = yaml.safe_load(f.read_text())
    assert data["product"]["offer"]["entry"] == long_offer

    with pytest.raises(ValueError, match="max"):
        save_offer(f, "B" * (MAX_OFFER_CHARS + 1))


def _fake_request(payload: dict, principal: str = "agent"):
    import json
    from starlette.requests import Request

    raw = json.dumps(payload).encode("utf-8")

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/offer/propose",
        "headers": [(b"content-type", b"application/json")],
    }
    req = Request(scope, receive)
    req.state.principal = principal
    return req


@pytest.mark.asyncio
async def test_propose_offer_validates_length_and_pushes_company_refresh(tmp_path, monkeypatch):
    import json
    from sellbird import dashboard
    from sellbird.offer import MAX_OFFER_CHARS, PROPOSED_KEY
    from sellbird.state import StateManager

    db_path = tmp_path / "sellbird.db"
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    bus = dashboard._NavBus()
    monkeypatch.setattr(dashboard, "_nav", bus)

    # Overflow is rejected loudly with HTTP 400 (never silently truncated)
    over = await dashboard.propose_offer(_fake_request({"entry": "X" * (MAX_OFFER_CHARS + 1)}))
    assert over.status_code == 400
    assert bus.seq == 0

    # Multi-sentence offer (>300 chars) is stored in full and pushes a live 'company' refresh
    entry = "This business runs lean. " * 20  # 500 chars
    res = await dashboard.propose_offer(_fake_request({"entry": entry, "why": "Shifted CTA to self-serve"}))
    assert res["ok"] is True

    state = StateManager(db_path=str(db_path))
    stored = json.loads(await state.get_setting(PROPOSED_KEY))
    assert stored["entry"] == entry.strip()
    assert stored["why"] == "Shifted CTA to self-serve"
    assert bus.next_after(0) == {"seq": 1, "refresh": "company"}


@pytest.mark.asyncio
async def test_agent_propose_signals_pushes_signals_refresh(tmp_path, monkeypatch):
    from sellbird import dashboard
    from sellbird.signals import seed_signal_catalog
    from sellbird.state import StateManager

    db_path = tmp_path / "sellbird.db"
    monkeypatch.setattr(dashboard, "DB_PATH", db_path)
    bus = dashboard._NavBus()
    monkeypatch.setattr(dashboard, "_nav", bus)

    state = StateManager(db_path=str(db_path))
    await state.init_db()
    await seed_signal_catalog(state)
    await state.set_signal_status("HIRING_ROLE", "rejected")

    res = await dashboard.propose_signals(_fake_request({"codes": ["HIRING_ROLE"]}, principal="agent"))
    assert res["proposed"] == ["HIRING_ROLE"]
    assert bus.next_after(0) == {"seq": 1, "refresh": "signals"}
