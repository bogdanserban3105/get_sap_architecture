from hdbcli import dbapi
import xml.etree.ElementTree as ET
import os
import pandas as pd

# === READ CREDENTIALS FROM FILE ===
def load_hana_credentials(filename="hana_credentials.txt"):
   creds = {}
   with open(filename, "r") as f:
       for line in f:
           if '=' in line:
               key, value = line.strip().split('=', 1)
               creds[key.strip()] = value.strip()
   # Convert port to int
   creds["port"] = int(creds["port"])
   return creds


def fetch_calcview_xml(package, name, cursor):
    query = f"""
    SELECT CDATA
    FROM "_SYS_BIC"."NNROOT.Z00_Applications.TechnicalControl.HANA/CV_ACTIVE_OBJECT"
    WHERE PACKAGE_ID LIKE '{package}'
        AND OBJECT_NAME = '{name}'
        AND OBJECT_SUFFIX = 'calculationview'
    """
    cursor.execute(query)
    row = cursor.fetchone()
    return row[0] if row else None

def fetch_calcview_schema_tab(package, name, cursor):
    query = f"""
    SELECT *
    FROM "_SYS_BI"."BIMC_PROPERTIES" 
    WHERE CATALOG_NAME LIKE '{package}' 
    AND CUBE_NAME = '{name}'
    """
    cursor.execute(query)
    columns = [desc[0] for desc in cursor.description]  # Extract column names from cursor
    rows = cursor.fetchall()  # Fetch all rows from the query

    # Create DataFrame
    df = pd.DataFrame(rows, columns=columns)
    return df


def parse_data_sources(xml_str):
    tree = ET.ElementTree(ET.fromstring(xml_str))
    data_sources_parent = tree.find(".//dataSources")  # Check for the dataSources parent element
    extracted_data_sources = []

    if data_sources_parent is not None:
        for ds in data_sources_parent.findall("DataSource"):
            ds_id = ds.attrib.get("id")
            ds_type = ds.attrib.get("type")  # e.g., "CALCULATION_VIEW"
            resource_uri = ds.find("resourceUri").text if ds.find("resourceUri") is not None else None
            
            # Initialize package path and object name
            package_path = None
            object_name = None
            
            if resource_uri:
                # Assuming resource_uri format is like "/NNROOT.Z00_Applications.LEGO.UPO_MPO.OUT/calculationviews/YourObjectName"
                # Split the resource URI to find the package path and object name
                uri_parts = resource_uri.split('/')
                if len(uri_parts) > 2:  # Ensure there are enough parts in the URI
                    # Construct package path from the relevant parts
                    package_path = '/'.join(uri_parts[1:-2])  # Join all parts except the first and last
                    object_name = uri_parts[-1]  # The last part is the object name

            extracted_data_sources.append({
                "id": ds_id,
                "type": ds_type,
                "resourceUri": resource_uri,
                "packagePath": package_path,
                "objectName": object_name
            })
    
    return extracted_data_sources

def save_schema_to_csv(package, name, output_dir, cursor):
    df = fetch_calcview_schema_tab(package, name, cursor)
    if not df.empty:
        # Construct the file path
        csv_path = os.path.join(output_dir, f"{name}_schema.csv")
        # Save DataFrame to CSV
        df.to_csv(csv_path, index=False)
        print(f"Schema saved to: {csv_path}")
    else:
        print(f"No data found for: {package}/{name}")

def extract_recursive(package, name, VISITED, output_dir, cursor):
    key = f"{package}/{name}"
    if key in VISITED:
        return
    VISITED.add(key)

    print(f"Extracting: {key}")
    xml = fetch_calcview_xml(package, name, cursor)
    if not xml:
        print(f"Warning: {key} not found.")
        return

    with open(os.path.join(output_dir, f"{name}.xml"), "w", encoding="utf-8") as f:
        f.write(xml)

    # Save the schema to CSV
    save_schema_to_csv(package, name, output_dir, cursor)
    # Parse the data sources from the fetched XML
    data_sources = parse_data_sources(xml)
    
    # Iterate over the parsed data sources and extract recursively
    for ds in data_sources:
        sub_pkg = ds['packagePath']  # Get the package path
        sub_name = ds['objectName']   # Get the object name
        if sub_pkg and sub_name:       # Check that both are valid
            extract_recursive(sub_pkg, sub_name, VISITED, output_dir, cursor)


# HANA_CONFIG = load_hana_credentials()

# START_VIEW = {
#    "package": "NNROOT.Z00_Applications.LEGO.UPO_MPO.DATALOADS.UPO_MPO_DATASET",        
#    "name": "CV_DLO_PX_BASE"              
# }

# OUTPUT_DIR = "./CV_DLO_PX_BASE"
# os.makedirs(OUTPUT_DIR, exist_ok=True)

# NAMESPACE = {'calculation': 'http://www.sap.com/ndb/BiModelCalculation.ecore'}
# VISITED = set()

# # === DB CONNECTION ===
# conn = dbapi.connect(
#    address=HANA_CONFIG["host"],
#    port=HANA_CONFIG["port"],
#    user=HANA_CONFIG["user"],
#    password=HANA_CONFIG["password"],
#    encrypt=True,
#    sslValidateCertificate=True

# )
# cursor = conn.cursor()

# # === RUN EXTRACTION ===
# extract_recursive(START_VIEW["package"], START_VIEW["name"], OUTPUT_DIR)

# # === CLEANUP ===
# cursor.close()
# conn.close()

# print("\nExtraction complete. All XML files saved to:", OUTPUT_DIR)

def extract_cv_lineage_from_hana(start_view_package, start_view_name, output_dir):
    # Load HANA credentials
    HANA_CONFIG = load_hana_credentials()

    # Define the start view
    START_VIEW = {
       "package": start_view_package,        
       "name": start_view_name              
    }

    # Create output directory if it does not exist
    os.makedirs(output_dir, exist_ok=True)

    NAMESPACE = {'calculation': 'http://www.sap.com/ndb/BiModelCalculation.ecore'}
    VISITED = set()

    # === DB CONNECTION ===
    conn = dbapi.connect(
       address=HANA_CONFIG["host"],
       port=HANA_CONFIG["port"],
       user=HANA_CONFIG["user"],
       password=HANA_CONFIG["password"],
       encrypt=True,
       sslValidateCertificate=True
    )
    cursor = conn.cursor()

    try:
        # === RUN EXTRACTION ===
        extract_recursive(START_VIEW["package"], START_VIEW["name"], VISITED, output_dir, cursor)

    finally:
        # === CLEANUP ===
        cursor.close()
        conn.close()

    print("\nExtraction complete. All XML files saved to:", output_dir)


package = 'NNROOT.Z00_Applications.ReInsurance.Modeling'
cv = 'cv_lego_bl_init_union_all'
output = 'recursive-output'

extract_cv_lineage_from_hana(package, cv, output)