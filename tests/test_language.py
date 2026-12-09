"""Script-based language detection and the reply-language guardrail (model-independent)."""

from conftest import make_context

from review_response.generator import ReviewRow
from review_response.guardrails import check_response
from review_response.language import detect_language, written_in
from review_response.schemas import ReviewContext
from tests.test_guardrails import GUIDELINES

HINDI = "स्टाफ ने बहुत अच्छे से समझाया और मेरा काम जल्दी हो गया। धन्यवाद।"
TAMIL = "மருந்துகள் எல்லாம் கிடைத்தது, ஊழியர்கள் நன்றாக உதவினார்கள்."


def test_detects_indian_scripts_and_leaves_latin_text_undecided() -> None:
    assert detect_language(HINDI) == "Hindi"
    assert detect_language(TAMIL) == "Tamil"
    assert detect_language("Good staff") == ""  # English
    assert detect_language("bahut achha service tha") == ""  # romanised Hindi reads as Latin: reply in English unless the column says otherwise
    assert detect_language("Good staff ✓") == ""  # a single non-Latin glyph is noise
    assert detect_language("") == ""


def test_written_in_checks_the_dominant_script() -> None:
    assert written_in("धन्यवाद पूजा! आपका काम जल्दी हुआ। ICICI Bank", "Hindi")
    assert not written_in("Thank you Pooja, glad your work was done quickly. ICICI Bank", "Hindi")
    assert written_in("Thanks for the kind words, Senthil.", "English")
    assert written_in("Thanks ji, bahut khushi hui!", "Hinglish")
    assert not written_in("நன்றி செந்தில்.", "English")
    assert written_in("", "Tamil")  # nothing to judge; the empty-response check reports this one


def test_guardrail_rejects_a_reply_in_the_wrong_language() -> None:
    verdict = check_response("Thank you Pooja, glad the branch could help quickly.", GUIDELINES, 400, HINDI, "Hindi")
    assert verdict.issues == ["not written in Hindi"]
    assert check_response("धन्यवाद पूजा, हमें खुशी है कि आपका काम जल्दी हो गया।", GUIDELINES, 400, HINDI, "Hindi").passed
    assert check_response("Thanks, Priya.", GUIDELINES, 400, "Good", "").passed  # no language requested: not checked


def test_reply_language_comes_from_the_script_not_from_the_model(make_generator, review) -> None:
    """qwen2.5:7b labelled plain English as "Tanglish" and Hindi as "Hinglish"; the script decides, not the model."""
    context = make_context()
    context.language = "Tanglish"
    generator, _ = make_generator(context, ["Glad our team looked after you, Priya."])
    assert generator.generate(review).language == "English"

    hindi_review = ReviewRow(review_id="RV-HI", review_text=HINDI, brand_name="ICICI Bank", location_id="loc-madurai", reviewer_name="Pooja", star_rating=5)
    context = ReviewContext(sentiment="Positive", language="Hinglish", summary="Quick help from staff.")
    generator, llm = make_generator(context, ["Thank you Pooja, glad it was quick.", "धन्यवाद पूजा, हमें खुशी है कि आपका काम जल्दी हो गया।"])
    record = generator.generate(hindi_review)
    assert record.language == "Hindi" and record.response.startswith("धन्यवाद")
    assert record.attempts == 2 and "not written in Hindi" in llm.prompts[-1][1]


def test_input_language_column_and_brand_override_win_over_the_script(make_generator, review, brands) -> None:
    hindi_review = ReviewRow(review_id="RV-HI2", review_text=HINDI, brand_name="ICICI Bank", location_id="loc-madurai", star_rating=5, language="English")
    generator, _ = make_generator(make_context(), ["Glad the branch team could help quickly, Pooja."])
    assert generator.generate(hindi_review).language == "English"


def test_a_single_hindi_word_does_not_make_an_english_review_hindi() -> None:
    assert detect_language("Food was good लेकिन service slow") == ""
    assert detect_language("बहुत अच्छा Spice Garden") == "Hindi"  # the Latin part is just the store name


def test_written_in_ignores_business_names_and_unknown_languages() -> None:
    tamil_with_store = "நன்றி ரவி. Spice Garden Anna Nagar குழு மகிழ்ச்சி."
    assert not written_in(tamil_with_store, "Tamil")
    assert written_in(tamil_with_store, "Tamil", ignore=("Spice Garden Anna Nagar",))
    assert written_in("आपल्या अभिप्रायाबद्दल धन्यवाद", "Marathi")  # Devanagari, shared with Hindi
    assert written_in("Merci beaucoup", "French")  # no script table for it: cannot be checked, passes
