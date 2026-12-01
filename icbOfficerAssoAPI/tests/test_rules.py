"""Which marks count: the rules of the ballot entry system, read from a scan.

The same rules in every system (ballot entry, this scanner system, RS):

* a marked box is a vote even when the mark is not clear (faint, across the
  border, scribbled), as long as the post has no more marked boxes than seats;
* more marked boxes than seats makes every mark of the post invalid - the only
  invalid vote;
* a box the voter scribbled out is not a mark when the post has other marks;
* a dot, a light stain, ink beside an empty box is not a mark.
"""

from PIL import ImageDraw

from app.services.ocr_service import apply_post_rules, ocr_service
from app.utils.sample_ballot import draw_ballot
from tests.conftest import make_ballot_pdf, template_positions
from tests.test_api import candidates_by_voter_no, upload
from tests.test_ocr import build_layout

MAX_BY_POSITION = {i + 1: p["max_selections"] for i, p in enumerate(template_positions())}


def _marks(image):
    positions = template_positions()
    result = ocr_service.extract(image, build_layout(positions))
    assert result.layout_ok, result.warnings  # a box lost under an oversized X is put back on the grid
    apply_post_rules(result.marks, MAX_BY_POSITION)
    return {m.candidate_id: m for m in result.marks}


def _with_ink(image, dots=(), strokes=(), stains=()):
    """Add ink to the boxes of the given candidate ids.

    dots:    the pen only touched the paper - a small dot
    strokes: a short stroke of the pen, far too little ink for a clear mark
    stains:  a light grey blot (not pen ink)
    """
    boxes = {m.candidate_id: m.box for m in ocr_service.extract(image, build_layout(template_positions())).marks}
    image = image.copy()
    draw = ImageDraw.Draw(image)
    for candidate_id in dots:
        box = boxes[candidate_id]
        draw.ellipse([box.cx - 4, box.cy - 4, box.cx + 4, box.cy + 4], fill="black")
    for candidate_id in strokes:
        box = boxes[candidate_id]
        draw.line([(box.cx - box.w * 0.16, box.cy - box.h * 0.22), (box.cx + box.w * 0.16, box.cy + box.h * 0.22)], fill="black", width=6)
    for candidate_id in stains:
        box = boxes[candidate_id]
        draw.ellipse([box.cx - box.w * 0.18, box.cy - box.h * 0.22, box.cx + box.w * 0.18, box.cy + box.h * 0.22], fill=(175, 175, 175))
    return image


def test_x_across_the_border_counts():
    image = draw_ballot(template_positions(), {"101"}, outside={"103"}, seed=1)
    marks = _marks(image)
    assert marks[1].kind == "x" and marks[1].unclear is None and marks[1].void_reason is None
    assert marks[3].is_marked and marks[3].kind in ("x", "mark", "outside")
    assert marks[3].void_reason is None
    assert not marks[4].is_marked


def test_scribbled_box_counts_when_it_is_the_only_mark_of_the_post():
    image = draw_ballot(template_positions(), {"101"}, smudged={"105"}, seed=2)
    marks = _marks(image)
    assert marks[5].kind == "smudged" and marks[5].is_marked and marks[5].unclear
    assert marks[5].void_reason is None and not marks[5].cancelled


def test_scribbled_box_is_cancelled_when_the_post_has_another_mark():
    # the voter scribbled out 105 and marked 106: one vote for 106, no null vote
    image = draw_ballot(template_positions(), {"101", "106"}, smudged={"105"}, seed=5)
    marks = _marks(image)
    assert marks[5].cancelled and not marks[5].is_marked and marks[5].void_reason is None
    assert marks[6].is_marked and marks[6].void_reason is None
    # the rules can be applied again (a review, a recount): the same result
    apply_post_rules(list(marks.values()), MAX_BY_POSITION)
    assert marks[5].cancelled and not marks[5].is_marked and marks[6].void_reason is None


def test_faint_stroke_counts_when_the_other_box_is_empty():
    image = _with_ink(draw_ballot(template_positions(), {"101"}, seed=4), strokes=[3])
    marks = _marks(image)
    assert marks[3].kind == "faint" and marks[3].is_marked and marks[3].void_reason is None
    assert marks[3].confidence < 0.65  # the committee is asked to look at it
    assert not marks[4].is_marked and marks[4].kind == "none"


def test_dot_is_not_a_mark():
    # a dot beside a clear X: the X is the vote, the post is not over-voted
    image = _with_ink(draw_ballot(template_positions(), {"101"}, seed=4), dots=[2, 3])
    marks = _marks(image)
    assert marks[1].is_marked and marks[1].void_reason is None
    for candidate_id in (2, 3):
        assert not marks[candidate_id].is_marked and marks[candidate_id].kind == "none"
        assert marks[candidate_id].ignored == "small dot in the box"


def test_light_stain_is_not_a_mark():
    image = _with_ink(draw_ballot(template_positions(), {"101"}, seed=4), stains=[2, 3])
    marks = _marks(image)
    assert marks[1].is_marked and marks[1].void_reason is None
    for candidate_id in (2, 3):
        assert not marks[candidate_id].is_marked
        assert marks[candidate_id].ignored == "light stain in the box (not pen ink)"


def test_both_boxes_marked_is_invalid_even_when_one_mark_is_faint():
    # post 1: clear X + faint stroke; post 2: two faint strokes
    image = draw_ballot(template_positions(), {"101"}, seed=5)
    marks = _marks(_with_ink(image, strokes=[2, 3, 4]))
    for candidate_id in (1, 2, 3, 4):
        assert marks[candidate_id].is_marked, candidate_id
        assert "(ka)" in marks[candidate_id].void_reason, candidate_id


def test_scanner_specks_are_not_a_faint_mark():
    image = draw_ballot(template_positions(), {"101"}, noise=True, seed=6)
    marks = _marks(image)
    assert [cid for cid, m in marks.items() if m.is_marked] == [1]


def test_executive_member_unclear_marks_count_up_to_three():
    # 3 seats: X + X + faint stroke = 3 marked boxes -> all count; a 4th makes all four invalid
    image = draw_ballot(template_positions(), {"125", "126"}, seed=7)
    marks = _marks(_with_ink(image, strokes=[27]))
    assert all(marks[c].is_marked and marks[c].void_reason is None for c in (25, 26, 27))
    marks = _marks(_with_ink(image, strokes=[27, 28]))
    assert all("(ka)" in marks[c].void_reason for c in (25, 26, 27, 28))


async def test_rules_end_to_end(client, auth, election):
    """Unclear marks standing alone are counted; a post with both boxes marked is not."""
    pdf = make_ballot_pdf({"101", "102", "107"}, "rules.pdf", seed=3, outside={"103"}, smudged={"105"})
    ballot = (await upload(client, auth, election["id"], pdf))[0]
    assert ballot["status"] == "needs_review"  # counted, but the committee should look at it
    assert ballot["total_votes_extracted"] == 3  # 103 (across the border), 105 (scribbled), 107
    warnings = " ".join(ballot["ocr_warnings"])
    assert "(ka)" in warnings and "unclear mark" in warnings

    counts = await candidates_by_voter_no(client, election["id"])
    for voter_no in ("103", "105", "107"):
        assert counts[voter_no]["vote_count"] == 1
    for voter_no in ("101", "102"):
        assert counts[voter_no]["vote_count"] == 0

    detail = (await client.get(f"/api/ballots/{ballot['id']}", headers=auth)).json()
    reasons = {v["candidate_id"]: v["invalid_reason"] for v in detail["votes"]}
    assert len(reasons) == 5
    assert sum(1 for r in reasons.values() if r and "(ka)" in r) == 2
    assert sum(1 for r in reasons.values() if r is None) == 3


async def test_cancelled_mark_is_not_stored_as_a_vote(client, auth, election):
    """A scribbled-out box beside a clear mark: one vote, no null vote, ballot listed for a look."""
    pdf = make_ballot_pdf({"101", "106"}, "cancelled.pdf", seed=5, smudged={"105"})
    ballot = (await upload(client, auth, election["id"], pdf))[0]
    assert ballot["status"] == "needs_review"
    assert ballot["total_votes_extracted"] == 2
    assert "scribbled out by the voter" in " ".join(ballot["ocr_warnings"])
    counts = await candidates_by_voter_no(client, election["id"])
    assert counts["106"]["vote_count"] == 1 and counts["105"]["vote_count"] == 0
    detail = (await client.get(f"/api/ballots/{ballot['id']}", headers=auth)).json()
    assert all(v["invalid_reason"] is None for v in detail["votes"]) and len(detail["votes"]) == 2
