from viska_server.textclean import join_segments


def test_whole_edge_lines_are_dropped() -> None:
    assert join_segments(["Textning: Stina Hedin", "Hej, vi ses.", "Tack för att du tittade!"]) == "Hej, vi ses."


def test_glued_last_sentence_is_dropped() -> None:
    assert join_segments(["Vi ses vid lunch. Uppdrag granskning."]) == "Vi ses vid lunch."


def test_blank_edges_do_not_shield_a_line() -> None:
    assert join_segments(["<|nospeech|>", "Kom ihåg mjölken.", "www.sdimedia.se", "<|nospeech|>"]) == "Kom ihåg mjölken."


def test_real_sentences_are_kept() -> None:
    texts = ["Jag såg Uppdrag granskning i går.", "Tack så mycket. Läs mer på svt.se om du vill."]
    assert join_segments(texts) == " ".join(texts)
