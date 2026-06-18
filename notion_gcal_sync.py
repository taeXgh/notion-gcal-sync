import os
from dotenv import load_dotenv, dotenv_values
import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build
import datetime

load_dotenv()
# --- Configuration ---
NOTION_TOKEN = os.getenv("NOTION_TOKEN")
NOTION_DATABASE_ID = os.getenv("NOTION_DATABASE_ID")
GOOGLE_CALENDAR_ID = os.getenv("GOOGLE_CALENDAR_ID")
SERVICE_ACCOUNT_FILE = os.getenv("SERVICE_ACCOUNT_FILE")


SCOPES = ['https://www.googleapis.com/auth/calendar']
NOTION_API_VERSION = "2025-09-03" # The latest API version Notion provides

# Notion API headers
NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": NOTION_API_VERSION,
    "Content-Type": "application/json"
}

def get_notion_tasks():
    """Fetches tasks from Notion database that have a 'Due Date'."""
    url = f"https://api.notion.com/v1/databases/{NOTION_DATABASE_ID}/query"

    # Filter for pages that have a 'Due Date' property and are not 'Done' (if a 'Status' property exists)
    filter_payload = {
        "filter": {
            "and": [
                {
                    "property": "Due Date",
                    "date": {
                        "is_not_empty": True
                    }
                }
                # Optional: Add a status filter
                # {
                #     "property": "Status",
                #     "select": {
                #         "does_not_equal": "Done"
                #     }
                # }
                # {
                #     "filter": {
                #             "and":[
                #                 {
                #                     "property": "Due Date",
                #                     "date": {
                #                         "is_not_empty": true
                #                     }
                #                 }
                                
                #             ]
                #     },
                #     "sorts": [
                #         {
                #         "property": "Certification Name",
                #         "direction": "ascending"
                #         }
                #     ]
                # }
            ]
        }
    }

    try:
        response = requests.post(url, headers=NOTION_HEADERS, json=filter_payload)
        response.raise_for_status() # Raise an exception for HTTP errors
        data = response.json()

        tasks = []
        for page in data.get('results', []):
            page_id = page['id']
            properties = page['properties']

            # Extract Name (title)
            name_prop = properties.get('Name', {}).get('title', [])
            task_name = name_prop[0]['plain_text'] if name_prop else 'Untitled Task'

            # Extract Due Date
            due_date_prop = properties.get('Due Date', {}).get('date')
            if not due_date_prop:
                continue # Skip tasks without a due date

            start_date_str = due_date_prop.get('start')
            end_date_str = due_date_prop.get('end') or start_date_str # If no end date, use start date

            # Construct Notion page URL
            notion_page_url = page.get('url')

            tasks.append({
                'id': page_id,
                'name': task_name,
                'start_date': start_date_str,
                'end_date': end_date_str,
                'url': notion_page_url
            })
        return tasks
    except requests.exceptions.RequestException as e:
        print(f"Error fetching Notion tasks: {e}")
        return []

def get_google_calendar_service():
    """Authenticates and returns the Google Calendar service object."""
    try:
        credentials = service_account.Credentials.from_service_account_file(
            SERVICE_ACCOUNT_FILE, scopes=SCOPES
        )
        service = build('calendar', 'v3', credentials=credentials)
        return service
    except Exception as e:
        print(f"Error authenticating Google Calendar: {e}")
        return None

def sync_notion_to_gcal():
    """Main function to sync Notion tasks to Google Calendar."""
    notion_tasks = get_notion_tasks()
    if not notion_tasks:
        print("No Notion tasks with due dates found or an error occurred.")
        return

    service = get_google_calendar_service()
    if not service:
        print("Could not initialize Google Calendar service.")
        return

    print(f"Found {len(notion_tasks)} Notion tasks to process.")

    # Get existing events from GCal that were previously synced by this script
    # We use extendedProperties to store the Notion page ID for mapping
    # Fetch events for a reasonable future range, e.g., 6 months
    time_min = datetime.datetime.utcnow().isoformat() + 'Z' # now
    time_max = (datetime.datetime.utcnow() + datetime.timedelta(days=180)).isoformat() + 'Z' # 6 months from now

    existing_events_map = {} # Map Notion ID to GCal event
    try:
        events_result = service.events().list(
            calendarId=GOOGLE_CALENDAR_ID,
            timeMin=time_min,
            timeMax=time_max,
            singleEvents=True,
            orderBy='startTime',
            privateExtendedProperty=[f'notion_page_id'] # Filter for events with our custom property
        ).execute()

        for event in events_result.get('items', []):
            notion_id_in_event = event.get('extendedProperties', {}).get('private', {}).get('notion_page_id')
            if notion_id_in_event:
                existing_events_map[notion_id_in_event] = event
    except Exception as e:
        print(f"Error fetching existing Google Calendar events: {e}")
        # Continue without existing map, might create duplicates if not handled carefully

    for task in notion_tasks:
        notion_id = task['id']
        task_name = task['name']
        start_date_str = task['start_date']
        end_date_str = task['end_date']
        task_url = task['url']

        # Determine if it's an all-day event or specific time
        if 'T' in start_date_str: # Contains time component
            start = {'dateTime': start_date_str, 'timeZone': 'UTC'} # Assuming UTC from Notion
            end = {'dateTime': end_date_str, 'timeZone': 'UTC'}
        else: # All-day event
            start = {'date': start_date_str}
            end = {'date': (datetime.datetime.strptime(end_date_str, '%Y-%m-%d') + datetime.timedelta(days=1)).strftime('%Y-%m-%d')}


        event_body = {
            'summary': f"[Notion] {task_name}",
            'description': f"Task from Notion: {task_url}",
            'start': start,
            'end': end,
            'extendedProperties': {
                'private': {
                    'notion_page_id': notion_id
                }
            }
        }

        existing_event = existing_events_map.get(notion_id)

        if existing_event:
            # Check if event needs update (simple check for title/date change)
            current_summary = existing_event.get('summary')
            current_start_date = existing_event.get('start', {}).get('dateTime') or existing_event.get('start', {}).get('date')
            current_end_date = existing_event.get('end', {}).get('dateTime') or existing_event.get('end', {}).get('date')

            # Notion provides ISO format, GCal might return simplified. Compare effectively.
            # Simplified comparison: if summary or start date has changed
            if current_summary != event_body['summary'] or current_start_date != start_date_str or current_end_date != end_date_str:
                try:
                    updated_event = service.events().update(
                        calendarId=GOOGLE_CALENDAR_ID,
                        eventId=existing_event['id'],
                        body=event_body
                    ).execute()
                    print(f"Updated event for Notion task: {task_name} (ID: {notion_id})")
                except Exception as e:
                    print(f"Error updating event for Notion task {notion_id}: {e}")
            else:
                # print(f"No update needed for Notion task: {task_name}")
                pass
        else:
            # Create new event
            try:
                created_event = service.events().insert(
                    calendarId=GOOGLE_CALENDAR_ID,
                    body=event_body
                ).execute()
                print(f"Created new event for Notion task: {task_name} (ID: {notion_id})")
            except Exception as e:
                print(f"Error creating event for Notion task {notion_id}: {e}")

    # Optional: Delete GCal events that no longer exist in Notion or are marked as 'Done'
    # This would require fetching all relevant GCal events first and comparing their notion_page_id
    # against the current list of active notion_tasks.
    # For simplicity, this part is omitted in the initial script but is a crucial next step for robust sync.

if __name__ == "__main__":
    # Install dependencies:
    # pip install requests google-auth-oauthlib google-api-python-client
    sync_notion_to_gcal()