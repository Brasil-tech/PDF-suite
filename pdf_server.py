from flask import Flask, request, send_file, jsonify, send_from_directory
from flask_cors import CORS
import fitz # PyMuPDF
import io

app = Flask(__name__)
CORS(app)

@app.route('/')
def index():
    # Serve the specific HTML file
    return send_file('SUITE (2).html')

def compress_pdf_vector(input_data, output_stream):
    """
    Compresses PDF using PyMuPDF (fitz), which is a C-based library 
    (same engine as SumatraPDF).
    garbage=4: Deduplicates objects + clean unused
    deflate=True: Compresses uncompressed streams
    """
    # Open PDF from memory stream
    pdf_document = fitz.open(stream=input_data, filetype="pdf")
    
    # Save with maximum garbage collection (deduplication) and stream compression
    # garbage=4 -> Remove unused objects, compact xref, check streams, deduplicate content
    pdf_document.save(output_stream, garbage=4, deflate=True)
    pdf_document.close()

@app.route('/status', methods=['GET'])
def status():
    return jsonify({"status": "online", "engine": "PyMuPDF (fitz)"})

@app.route('/compress', methods=['POST'])
def compress():
    if 'file' not in request.files:
        return jsonify({"error": "No file uploaded"}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({"error": "No file selected"}), 400

    try:
        # Read file into memory
        input_bits = file.read()
        
        # Calculate size safely
        original_size = len(input_bits)
        
        output_data = io.BytesIO()

        # Perform compression
        compress_pdf_vector(input_bits, output_data)
        
        # Prepare for send
        output_data.seek(0)
        compressed_size = output_data.getbuffer().nbytes
        
        if original_size > 0:
            ratio = (1 - (compressed_size / original_size)) * 100
        else:
            ratio = 0

        print(f"[INFO] Compressed {file.filename}: {original_size/1024:.1f}KB -> {compressed_size/1024:.1f}KB ({ratio:.1f}%)")

        return send_file(
            output_data,
            as_attachment=True,
            download_name=f"compressed_{file.filename}",
            mimetype='application/pdf'
        )

    except Exception as e:
        print(f"[ERROR] {str(e)}")
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    print("="*50)
    print("[INFO] PDF Suite Python Backend Started (Engine: PyMuPDF)")
    print("[INFO] Server running at http://localhost:5001")
    print("Keep this window open while using 'Compressor 2'")
    print("="*50)
    app.run(port=5001, debug=True)
