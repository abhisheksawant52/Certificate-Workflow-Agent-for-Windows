# Certificate Workflow Agent for Windows

A local Windows desktop app for managing the certificate process. It reads the linked Google Sheet, prepares and tracks applicant photos, opens TeachLoop and SBY in Playwright, downloads the latest matching TeachLoop PDF, places the applicant photo, and submits the SBY registry form when required fields match.

## What it does

- Connects to the response spreadsheet and a Drive folder using Google OAuth.
- Finds the response tab by the supplied tab GID, reads the header row, and syncs submissions.
- Uses the form's uploaded photo link when available, including PDF uploads containing a portrait; it extracts the best photo from a linked PDF. Otherwise it suggests likely photos by comparing the combined first and last name with Drive filenames.
- Stores only applicant name, email, member ID, course/batch, issue date, selected photo ID, and workflow records locally. It does not copy government ID numbers, birth dates, family details, addresses, or other form answers into its ledger.
- Uses local AI background removal and 207×266 photo preparation with a human spot-check requirement.
- Can add the approved portrait to the downloaded certificate PDF at the upper-right placement shown in the sample, or open Canva for a manual edit.
- Keeps portal passwords out of the app. You sign in locally; the persistent Playwright browser profile stays on this Windows user profile.

## Quick start

For normal use, run **`setup_windows.bat`** once, then run **`start_agent.bat`** whenever you want to open the app. The response sheet syncs automatically when the app starts. To refresh it later, click **Sync now** in the app; it saves your current settings and reloads the Google Sheet. The first time you use the agent, sign in to the website in the browser window it opens and complete the site's OTP authentication when prompted. The browser profile saves the login session locally, so you may not need to sign in on later runs; the website can still ask you to authenticate again.

`setup_windows.bat` installs the app's dependencies. It requires Python 3.11 or newer and an internet connection. If setup reports that Python is missing, or if Google access has not yet been configured, see the reference instructions below.

## First-time setup reference

### Part A: Install Python

1. Open the official [Python for Windows download page](https://www.python.org/downloads/windows/).
2. Download and run the latest Python 3.11 or newer Windows installer.
3. On the first installer screen, check **Add python.exe to PATH**, then choose **Install Now**.
4. When installation finishes, open the Windows Start menu, type `Command Prompt`, and open it. Enter `py --version`. Confirm it reports Python 3.11 or newer. Close Command Prompt.

### Part B: Set up Google access (one time)

The agent needs your Google account's permission to read the linked sheet and the photo folder. It requests read-only Sheets and Drive access.

1. Open the [Google Cloud Console](https://console.cloud.google.com/) and sign in with the Google account that can view the response spreadsheet and applicant photos.
2. Create a Cloud project for this app, or select a project you control.
3. In **APIs & Services > Library**, find and enable both **Google Sheets API** and **Google Drive API**.
4. Open **Google Auth Platform**. Complete the app branding and audience setup. If the app is in **Testing** mode, add your Google account under **Test users** and save.
5. Open **Google Auth Platform > Clients** (or **APIs & Services > Credentials**, depending on the Console view). Choose **Create client** / **Create credentials > OAuth client ID**.
6. Set the application type to **Desktop app**, give it a name such as `Certificate Workflow Agent`, and create it.
7. Download the JSON file for that client. Rename it to `credentials.json` and place it in the same folder as `certificate_agent.py`. Keep this file private; do not email it or upload it to a public site.

Google's current walkthroughs: [Sheets API Python quickstart](https://developers.google.com/workspace/sheets/api/quickstart/python) and [OAuth for desktop apps](https://developers.google.com/identity/protocols/oauth2/native-app).

### Part C: Install and start the app

1. Make sure the project folder contains `certificate_agent.py`, `requirements.txt`, `setup_windows.bat`, and `start_agent.bat`. Keep `credentials.json` in this same folder.
2. Double-click **setup_windows.bat**. A command window installs the Google, Playwright, PDF, and image-processing libraries into the isolated `.venv` folder. This needs an internet connection and several hundred MB of free disk space. Keep the window open until it says setup is complete, then press a key to close it. When updating, close the agent first.
3. Double-click **start_agent.bat**. The Certificate Workflow Agent window should open using `.venv`.
4. The form has a **Profile Photo to add in certificate** response column (column Z). Set this exact header in **Photo upload header** and leave **Drive photo folder ID** blank initially; the agent follows the row's Drive link and downloads either an image or a PDF containing the photo. For filename matching as a fallback, enter the actual Drive folder ID (the text after `/folders/` in the URL), not its display name. Images and PDFs directly in that folder can be searched.
5. For this sheet, enter `First Name` in **First / full name header**, `Last Name` in **Last name header**, and `Profile Photo to add in certificate` in **Photo upload header**. **Email column header** is optional; name matching uses the combined first and last name, not email. If you use email for sheet-row identity, enter `Email address`. Leave **Date column header** blank unless you verify a specific date field. The sheet has two columns named `End Date`, so do not guess which one to use.
6. Click **Save settings**. The agent syncs the sheet automatically each time it starts. On first connection, a browser window opens. Sign in to the Google account that has access to the sheet and Drive photos, review the requested read-only access, and approve it. Return to the app after the browser confirms access.
7. Check that response rows appear. Review photo suggestions and approve the correct one before continuing. If the app cannot find a candidate, choose the photo file manually.

The response sheet is prefilled in the app. It uses tab GID `1187210746`; if that tab is renamed, the app will still find it by GID. If your files are in another spreadsheet or tab, update the **Spreadsheet ID** or **Sheet tab GID** settings.

## Daily certificate workflow

1. Start the app by double-clicking `start_agent.bat`. It automatically syncs the response sheet on launch. Click **Sync now** whenever you want to refresh the list while the app is open.
2. Sync reads each response and its exact row-linked photo URL without downloading every file. When you run a selected applicant, it downloads only that row's photo; if the Drive link is a PDF, it extracts the best photo image from the PDF first.
3. Choose **Prepare photo folder (207×266)**. If form photos were downloaded, the agent uses that folder automatically; otherwise, select the folder containing the source photos. It creates a `_processed` subfolder, preserves each source filename stem (including `row_N`), applies only 90-degree rotations, removes the background locally, composites on white, and crops/resizes to 207×266. No-face results are center-cropped and flagged; outputs below 15 KB are flagged in the CSV report.
4. Contact-sheet review is available for manual batch preparation. The single-click workflow prepares the selected applicant's matched photo automatically and does not wait for a photo approval prompt.
5. Choose **Run next certificate automatically**. In the visible Playwright browser, sign in if prompted. The agent waits for TeachLoop **Credentials → Dashboard → Issued Certificates**, clears the date filters, resets pagination to page 1, and first tries the selected applicant's name in **Search by title**. If the box doesn't search recipients, it scans forward from the newest page and stops when it finds that applicant. The page number and rows checked appear in the status bar. It previews and downloads the latest matching PDF to Windows **Downloads**, finds the applicant's exact form-linked photo or a strong filename match in accessible Drive, prepares the photo at 207×266, places it on the PDF, opens Downloads, fills the SBY Certificate Registry form, and submits it.
6. If the sheet's `Batch` exactly matches an SBY course option, the agent selects it and submits automatically. If the course is not an exact match, it pauses so you can select the correct course and submit. The SBY certificate is published publicly when issued. Leave optional YCB PDF blank unless you have a separate YCB certificate.
7. Verify the new row in the SBY registry. The applicant can download the published certificate from the SBY website.

TeachLoop may request an OTP; SBY may request its username and password. Enter them directly in the Playwright browser, not in chat or project files. The browser profile persists locally between runs. If SBY sign-in is needed during a run, sign in there and click **Run next certificate automatically** again; the agent resumes using the saved TeachLoop and photo PDFs.

The automatic workflow saves the TeachLoop source PDF and the photo-composited final PDF in your Windows **Downloads** folder. It applies the approved, processed applicant photo to the certificate PDF, opens the Downloads folder for review, then fills and submits the SBY **Certificate Registry** form when the required applicant and course fields are available. Canva remains an optional manual alternative; if you edit there, export a PDF and use the final-PDF attachment action before submitting.

The **Run next certificate automatically** button starts from the certificate website, matches its recipient name to the form response and uploaded Drive photo, then automates photo preparation, TeachLoop download, photo placement, SBY form completion, and issue when the course matches exactly. A progress bar and status text show the active stage. Sign-ins and an unmatched course choice remain manual. If no exact form photo or strong Drive filename match exists, the agent stops without uploading a certificate with an unverified person's photo. It processes one eligible certificate per click. Check the SBY registry after submission.

## Where local data is stored

Settings, the Google OAuth token, workflow database, cached photos, and Playwright browser profile are stored under `%LOCALAPPDATA%\CertificateWorkflowAgent` for the signed-in Windows user. The portal browser profile contains login session data; protect it like your browser profile. Source and final certificate PDFs are saved in your Windows **Downloads** folder. On the next sync, the agent also trims any older locally cached response rows down to the workflow fields above. To sign out of portals, use their Logout controls. To remove the agent's local working data, close the app and delete the `CertificateWorkflowAgent` folder from `%LOCALAPPDATA%`.

Never put passwords, session cookies, or service account private keys in this project. Keep `credentials.json` and the local OAuth token private.

## Troubleshooting

- **`py` is not recognized:** Re-run the Python installer, select **Add python.exe to PATH**, finish installation, and reopen Command Prompt.
- **Setup says it cannot find Python:** Install Python 3.11+ from the official link above, then double-click `setup_windows.bat` again.
- **`credentials.json` not found:** Check the filename is exactly `credentials.json` (not `credentials.json.json`) and it is beside `certificate_agent.py`.
- **Google says an API is disabled:** In the same Cloud project used for the OAuth client, enable both Google Sheets API and Google Drive API, then restart the app and sync again.
- **Google says access is denied or the app is unverified:** Confirm the signed-in account is listed as a test user in Google Auth Platform while the app is in Testing, and that this account has access to the sheet and photo folder.
- **Google shows `403 access_denied` for SBY Yoga:** In Google Cloud Console, switch to OAuth project `silken-inverter-377312`, open **Google Auth Platform > Audience**, and add `Abhisheksawant51@gmail.com` under **Test users** while Publishing status is **Testing**. Save, close the failed Google sign-in tab, and restart the agent to retry sync. Only a project owner/editor can change this list. Test-mode OAuth consent may need to be granted again after seven days.
- **No spreadsheet rows appear:** Check the exact name header, spreadsheet ID, tab GID, and Google account. The response tab needs column titles in its first row.
- **No Drive photos appear:** Confirm the Drive folder ID and ensure the image files are directly inside the folder (not in subfolders). Photo filenames containing the applicant's name are easier to match.
- **Need to reconnect Google:** Close the app, delete `%LOCALAPPDATA%\CertificateWorkflowAgent\google-token.json`, reopen the app, and connect again. This clears the saved local token so Google will ask for access again.
- **Playwright says Windows blocked `chrome.dll`:** Close and reopen the agent. It now launches the installed Google Chrome or Microsoft Edge with the agent's separate persistent browser profile instead of the bundled Playwright Chromium that Windows Application Control blocked. You do not need to reinstall the browser.
