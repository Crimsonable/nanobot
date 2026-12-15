from channel_gateway.attachments import attachment_from_content_url


def test_reference_from_content_url():
    assert attachment_from_content_url("https://files.example/report.pdf", "https://files.example/") == {
        "url": "https://files.example/report.pdf", "source": "content_url"}
