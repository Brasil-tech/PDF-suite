import requests
import io

def create_dummy_pdf():
    # Minimal PDF header/trailer
    return b"%PDF-1.4\n1 0 obj\n<<\n/Type /Catalog\n/Pages 2 0 R\n>>\nendobj\n2 0 obj\n<<\n/Type /Pages\n/Kids [3 0 R]\n/Count 1\n>>\nendobj\n3 0 obj\n<<\n/Type /Page\n/Parent 2 0 R\n/MediaBox [0 0 612 792]\n/Resources << >>\n>>\nendobj\nxref\n0 4\n0000000000 65535 f \n0000000010 00000 n \n0000000060 00000 n \n0000000111 00000 n \ntrailer\n<<\n/Size 4\n/Root 1 0 R\n>>\nstartxref\n190\n%%EOF"

def test_compressor():
    url = "http://localhost:5001/compress"
    pdf_content = create_dummy_pdf()
    
    files = {'file': ('test.pdf', pdf_content, 'application/pdf')}
    
    try:
        print(f"Sending request to {url}...")
        response = requests.post(url, files=files)
        
        print(f"Status Code: {response.status_code}")
        if response.status_code == 200:
            print("Success! PDF received.")
            print(f"Content-Length: {len(response.content)}")
            with open("compressed_output.pdf", "wb") as f:
                f.write(response.content)
        else:
            print(f"Error: {response.text}")
            
    except Exception as e:
        print(f"Exception: {e}")

if __name__ == "__main__":
    test_compressor()
