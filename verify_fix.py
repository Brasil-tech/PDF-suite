import requests

def test_frontend_serving():
    url = "http://localhost:5001/"
    try:
        print(f"Checking if frontend is served at {url}...")
        response = requests.get(url)
        
        if response.status_code == 200:
            content_snippet = response.text[:100]
            if "<!DOCTYPE html>" in content_snippet:
                print("Success! HTML served correctly.")
                print(f"Content Preview: {content_snippet}...")
            else:
                print("Warning: Content received but does not look like HTML.")
                print(f"Preview: {content_snippet}")
        else:
            print(f"Error: Server returned status {response.status_code}")
            
    except Exception as e:
        print(f"Exception: {e}")

if __name__ == "__main__":
    test_frontend_serving()
