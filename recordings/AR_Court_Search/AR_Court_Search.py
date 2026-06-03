import re
from playwright.sync_api import Playwright, sync_playwright, expect


def run(playwright: Playwright) -> None:
    browser = playwright.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()

    page.goto("https://caseinfo.arcourts.gov/opad")

    page.get_by_role(
        "textbox",
        name="Search By First Name"
    ).click()

    page.get_by_role(
        "textbox",
        name="Search By First Name"
    ).fill("{{first_name}}")

    page.get_by_role(
        "textbox",
        name="Search By First Name"
    ).press("Tab")

    page.get_by_role(
        "textbox",
        name="Search By Middle Name"
    ).fill("{{middle_name}}")

    page.get_by_role(
        "textbox",
        name="Search By Middle Name"
    ).press("Tab")

    page.get_by_role(
        "textbox",
        name="Search By Last Name"
    ).fill("{{last_name}}")

    page.get_by_role(
        "button",
        name="advanced filters"
    ).click()

    page.get_by_role(
        "textbox",
        name="Date of Birth"
    ).click()

    page.get_by_role(
        "textbox",
        name="Date of Birth"
    ).fill("{{date_of_birth}}")

    page.get_by_role(
        "combobox",
        name="County Name"
    ).click()

    page.get_by_role(
        "combobox",
        name="County Name"
    ).fill("{{county_name_search}}")

    page.get_by_role(
        "option",
        name="{{county_name_option}}"
    ).click()

    page.get_by_role(
        "combobox",
        name="Court Location"
    ).click()

    page.get_by_role(
        "option",
        name="{{court_location}}"
    ).click()

    page.get_by_role(
        "button",
        name="Search",
        exact=True
    ).click()

    page.get_by_test_id(
        "disclaimer-modal-accept"
    ).click()

    context.close()
    browser.close()


with sync_playwright() as playwright:
    run(playwright)
