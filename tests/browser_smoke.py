"""Run against a separately started server; creates and removes a synthetic account."""
import os, time, json
from pathlib import Path
from playwright.sync_api import sync_playwright
BASE=os.getenv('BASE_URL','http://127.0.0.1:8000')
OUT=Path(os.getenv('SCREENSHOT_DIR','/tmp/careerbridge-screenshots'));OUT.mkdir(parents=True,exist_ok=True)
with sync_playwright() as p:
    browser=p.chromium.launch(executable_path=os.getenv('CHROMIUM_PATH','/usr/bin/chromium'),args=['--no-sandbox'])
    page=browser.new_page(viewport={'width':1440,'height':1000},accept_downloads=True)
    errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
    page.goto(BASE);page.wait_for_selector('#jobs .job');page.screenshot(path=OUT/'landing.png',full_page=True)
    page.get_by_role('button',name='Explore sample').click();page.locator('#analyze').click()
    page.locator('#auth-form [name=email]').fill(f'qa-{time.time_ns()}@example.com');page.locator('#auth-form [name=password]').fill('test-password-123');page.get_by_role('button',name='Create account').click()
    page.wait_for_selector('#results:not([hidden])',timeout=20000);assert page.locator('#roles .role').count()==2
    page.locator('#detail .simulator input').first.check();page.locator('#detail .week input').first.check();page.wait_for_function("document.querySelector('#detail .week').classList.contains('completed')")
    with page.expect_download() as download:page.locator('#csv').click()
    assert download.value.suggested_filename.endswith('.csv')
    page.screenshot(path=OUT/'dashboard.png',full_page=True)
    page.reload();page.wait_for_function("document.querySelector('#auth-btn').textContent==='Sign out'");page.locator('#nav-history').click();page.locator('#history-list').get_by_role('button',name='Open').first.click();page.wait_for_selector('#results:not([hidden])');assert page.locator('#detail .week input').first.is_checked()
    page.set_viewport_size({'width':390,'height':844});page.locator('#results').scroll_into_view_if_needed();assert page.evaluate('document.documentElement.scrollWidth <= innerWidth');page.screenshot(path=OUT/'mobile.png',full_page=True)
    page.locator('#nav-account').click();page.locator('#delete-form input').fill('test-password-123');page.once('dialog',lambda d:d.accept());page.locator('#delete-form button').click();page.wait_for_function("document.querySelector('#auth-btn').textContent==='Sign in'")
    assert not errors,errors;browser.close();print('Browser smoke: registration, sample analysis, simulator, progress, CSV, reload, mobile layout, deletion passed.')
