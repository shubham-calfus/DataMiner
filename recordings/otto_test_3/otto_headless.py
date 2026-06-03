from playwright.sync_api import Playwright, sync_playwright


def run(playwright: Playwright) -> None:
    browser = playwright.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()


    page.goto("{{url}}")
    page.locator("a").filter(has_text="Search Case Records").click()
    page.get_by_role("link", name="MIDX - San Mateo County").click()
    page.wait_for_url("**/midx/**")
    page.get_by_role("tab", name="Person Search").click()
    page.get_by_role("textbox", name="First Name:").click()
    page.get_by_role("textbox", name="First Name:").fill("{{first_name}}")
    page.get_by_role("textbox", name="First Name:").press("Tab")
    page.get_by_role("textbox", name="Last Name:").fill("{{last_name}}")
    page.get_by_role("button", name="Submit").click()
    page.get_by_role("link", name="Criminal").click()

    # ---------------------
    context.close()
    browser.close()


with sync_playwright() as playwright:
    run(playwright)
