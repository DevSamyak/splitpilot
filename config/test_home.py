from django.templatetags.static import static
from django.urls import reverse


def test_home_serves_the_example_with_its_stylesheet(client):
    response = client.get(reverse("home"), secure=True)

    assert response.status_code == 200
    assert "Example expense" in response.text
    assert f'href="{static("css/app.css")}"' in response.text
