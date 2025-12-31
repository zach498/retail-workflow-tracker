import streamlit as st
import pandas as pd
import plotly.express as px
from datetime import date, timedelta, datetime
import os

# ==========================================
# 1. SETUP & MASTER SCHEMA ENFORCEMENT
# ==========================================
st.set_page_config(page_title="Retail Workflow Master v53", layout="wide")

# Stakeholder Owner Fields (Pulled from Master Data Mock)
OWNER_FIELDS = [
    "Category Assistant", "Category Manager", "Merch Planner", 
    "Merch Manager", "Supply Planner", "Supply Manager", "Sales Planner"
]

# Read-Only System Fields
SYSTEM_FIELDS = [
    "Description", "Vendor", "Universe", "Segment", "RP Type", 
    "Stores Ranged", "DCs Ranged", "Act ROS", "Workflow Status", "Risk Flags"
] + OWNER_FIELDS

# Editable User Inputs
EDITABLE_INPUTS = [
    "Article Code", "Indent/Local", "RP Type_Input", "Exp Range", "On Show Date", 
    "Exp DC Delivery Date", "Agreed Ship Date", "Likeline", "Self Likeline", 
    "ROS", "ROS Period", "POL", "Production Lead Time", "MOQ Type", 
    "MOQ Scope", "MOQ Val", "Grouping ID", "NP Built", "IBR Set", 
    "Auto Approve", "Dep Demand", "First MOQ", "Test PO"
]

# Combined Master Schema representing the full article lifecycle
EXPECTED_COLUMNS = SYSTEM_FIELDS + EDITABLE_INPUTS + [
    "Commercial_Done", "Merch_Done", "Sales_Done", "BWA_Done", "SP_Done", 
    "Indent/Local_Master", "SupplyMgr_Approved", "MerchMgr_Approved", "HeadMerch_Approved",
    "Status_History" # Stores a dictionary of {Status: Timestamp}
]

# Columns for the Commercial Assistant Bulk Template
CA_TEMPLATE_COLS = [
    "Article Code", "Indent/Local", "RP Type_Input", "Exp Range", 
    "On Show Date", "Exp DC Delivery Date", "Agreed Ship Date", 
    "POG Review ID", "Group ID"
]

# Initialize persistent session states
if 'master_db' not in st.session_state:
    st.session_state.master_db = pd.DataFrame(columns=EXPECTED_COLUMNS)

if 'ca_staging' not in st.session_state:
    st.session_state.ca_staging = pd.DataFrame(columns=EXPECTED_COLUMNS)

# Schema Guard: Force-injects missing columns into memory
for col in EXPECTED_COLUMNS:
    if col not in st.session_state.master_db.columns:
        st.session_state.master_db[col] = None

# ==========================================
# 2. DATA UTILITIES & LOOKUP
# ==========================================

def normalize_date(val):
    """Standardizes date formats into system date objects"""
    if pd.isna(val) or val == "" or val == "None":
        return None
    if isinstance(val, (date, datetime)):
        return val.date() if isinstance(val, datetime) else val
    for fmt in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(str(val), fmt).date()
        except ValueError:
            continue
    return val

def lookup_master_data(code):
    """Queries the mock_bigquery.csv for enrichment including owner columns"""
    csv_path = "mock_bigquery.csv"
    if os.path.exists(csv_path):
        try:
            df_lookup = pd.read_csv(csv_path)
            match = df_lookup[df_lookup['Article Code'].astype(str) == str(code)]
            return match.iloc[0].to_dict() if not match.empty else None
        except:
            return None
    return None

# ==========================================
# 3. STATUS MACHINE & RISK ENGINE
# ==========================================

def calculate_risks(row):
    """Logic for Critical Path and Store-based MOQ Cover"""
    risks = []
    osd = normalize_date(row.get('On Show Date'))
    
    if row.get('Indent/Local') == "Indent" and osd:
        try:
            prod_lead = float(row.get('Production Lead Time', 4) or 4)
            ship_lead = 6 
            total_req = prod_lead + ship_lead
            weeks_left = (osd - date.today()).days / 7
            if total_req > weeks_left:
                risks.append(f"🔴 Critical Path Risk")
        except: pass

    try:
        ros, moq = float(row.get('ROS', 0) or 0), float(row.get('MOQ Val', 0) or 0)
        target_s = float(row.get('Stores Ranged', 0) or 0) or float(row.get('Exp Range', 0) or 0)
        if ros > 0 and moq > 0 and target_s > 0:
            woc = moq / (ros * target_s)
            if woc > 10: 
                risks.append(f"🟠 MOQ Risk: {round(woc, 1)}w cover")
    except: pass
        
    return " | ".join(risks) if risks else "Clear"

def update_workflow_status(df):
    """Explicit Routing Gates with Full History Timestamp Ledger & Logic Restoration"""
    for i, row in df.iterrows():
        # A. Dates & Normalization
        osd = normalize_date(row.get('On Show Date'))
        edc = normalize_date(row.get('Exp DC Delivery Date'))
        if osd and not edc:
            edc = osd - timedelta(days=10)
        df.at[i, 'On Show Date'] = osd
        df.at[i, 'Exp DC Delivery Date'] = edc
        df.at[i, 'Agreed Ship Date'] = normalize_date(row.get('Agreed Ship Date'))
            
        # B. Data Retrieval for Gates
        exp = float(row.get('Exp Range', 0) or 0)
        act = float(row.get('Stores Ranged', 0) or 0)
        dcs = float(row.get('DCs Ranged', 0) or 0)
        act_ros = float(row.get('Act ROS', 0) or 0)
        exp_ros = float(row.get('ROS', 0) or 0)
        moq_val = float(row.get('MOQ Val', 0) or 0)

        # C. Gate 1 Validation Logic (RP Type & Origin)
        type_mismatch = str(row.get('RP Type_Input', '')).strip() != str(row.get('RP Type', '')).strip()
        master_origin = str(row.get('Indent/Local_Master', '')).strip()
        origin_mismatch = (master_origin != "" and str(row.get('Indent/Local', '')).strip() != master_origin)
        ros_gap = (act_ros > 0 and exp_ros > 0 and (abs(exp_ros - act_ros) / act_ros > 0.10))

        # D. WOC & Approval Logic
        woc = 0
        target_s = act if act > 0 else exp
        if exp_ros > 0 and target_s > 0 and moq_val > 0:
            woc = moq_val / (exp_ros * target_s)

        dual_approved = row.get('SupplyMgr_Approved') and row.get('MerchMgr_Approved')
        head_approved = row.get('HeadMerch_Approved')

        # E. Routing Hierarchy (Status Assignment)
        if pd.isna(row.get('Description')) or row.get('Description') == "":
            new_status = "Awaiting Article Creation"
        elif type_mismatch or origin_mismatch: 
            new_status = "Awaiting Master Data Alignment"
        elif dcs == 0:
            new_status = "Awaiting DC Ranging"
        elif not row.get('Commercial_Done'): 
            new_status = "Awaiting Commercial Action"
        elif exp > 0 and act < (exp * 0.9): 
            new_status = "Awaiting Ranging" 
        elif not row.get('Merch_Done'): 
            new_status = "Awaiting MP Action"
        elif ros_gap: 
            new_status = "Awaiting Forecast Alignment"
        elif not row.get('Sales_Done'): 
            new_status = "Awaiting Sales Planning"
        elif str(row.get('Indent/Local')) == "Indent" and not row.get('BWA_Done'): 
            new_status = "Awaiting BWA Action"
        elif woc > 10 and not head_approved:
            new_status = "Awaiting Head of Merch Approval"
        elif (5 <= woc <= 10) and not dual_approved:
            new_status = "Awaiting Manager Approval"
        elif not row.get('SP_Done'): 
            new_status = "Awaiting Supply Planning"
        else: 
            new_status = "Awaiting Arrival"
            
        # --- FULL HISTORY TIME TRACKING LOGIC ---
        history = row.get('Status_History')
        if not isinstance(history, dict):
            history = {}
        
        # Log timestamp only if this status is reached for the first time
        if new_status not in history:
            history[new_status] = datetime.now().strftime("%Y-%m-%d %H:%M")
            df.at[i, 'Status_History'] = history
        
        df.at[i, 'Workflow Status'] = new_status
        # ---------------------------------------

        # F. Detailed Blocker Reasoning Logic
        block_reason = "None"
        if new_status == "Awaiting Master Data Alignment":
            reasons = []
            if type_mismatch: reasons.append("RP Type Mismatch")
            if origin_mismatch: reasons.append("Origin Mismatch")
            block_reason = " & ".join(reasons)
        elif new_status == "Awaiting Forecast Alignment":
            variance = abs(exp_ros - act_ros) / act_ros if act_ros > 0 else 0
            block_reason = f"ROS Variance: {round(variance*100, 1)}% (>10% limit)"
        elif new_status == "Awaiting Head of Merch Approval":
            block_reason = f"High Risk: {round(woc, 1)}w Cover"
        elif new_status == "Awaiting Manager Approval":
            missing = []
            if not row.get('MerchMgr_Approved'): missing.append("Merch Mgr")
            if not row.get('SupplyMgr_Approved'): missing.append("Supply Mgr")
            block_reason = f"{round(woc, 1)}w Cover - Pending: {', '.join(missing)}"
            
        df.at[i, 'Blocker Reason'] = block_reason
        df.at[i, 'Risk Flags'] = calculate_risks(df.loc[i])
        
    return df
# ==========================================
# 4. USER INTERFACE NAVIGATION
# ==========================================
with st.sidebar:
    st.title("Workflow Portal v53")
    role = st.selectbox("Role Selection:", [
    "Commercial Assistant (CA)", "Merch Planner (MP)", 
    "Sales Planning (SP)", "Merch Manager", "Supply Manager", "Head of Merch",
    "BWA / Category", "Supply Planning (SUP)", "Dashboard", "All Submissions"
])
    st.divider()
    if st.button("🚨 Reset All Application Data"):
        st.session_state.master_db = pd.DataFrame(columns=EXPECTED_COLUMNS)
        st.session_state.ca_staging = pd.DataFrame(columns=EXPECTED_COLUMNS)
        st.rerun()

# ==========================================
# 5. ROLE: COMMERCIAL ASSISTANT (CA)
# ==========================================
if role == "Commercial Assistant (CA)":
    st.header("🛒 Commercial Input & Review")
    tab_single, tab_bulk = st.tabs(["Single Entry Form", "Bulk Upload"])
    
    with tab_single:
        with st.form("ca_form", clear_on_submit=True):
            c1, c2, c3 = st.columns(3)
            art_code = c1.text_input("Article Code*")
            ind_loc = c1.selectbox("Type*", ["Local", "Indent"])
            rpt_in = c1.selectbox("Expected RP Type*", ["RP", "SR", "SN"])
            exp_range = c1.number_input("Expected Stores*", min_value=1, value=178)
            osd_in = c2.date_input("On Show Date*", value=None)
            dc_in = c2.date_input("Exp DC Date (Optional)", value=None)
            ship_in = c2.date_input("Agreed Ship Date (Indent Only)", value=None, disabled=(ind_loc == "Local"))
            pog_id, grp_id = c3.text_input("POG Review ID"), c3.text_input("Group ID")
            
            if st.form_submit_button("Stage for Review"):
                if not art_code or not osd_in:
                    st.error("Article Code and On Show Date are mandatory!")
                else:
                    new_entry = {col: None for col in EXPECTED_COLUMNS}
                    master = lookup_master_data(art_code)
                    if master: 
                        new_entry.update(master)
                        new_entry['Indent/Local_Master'] = master.get('Indent/Local')
                    
                    new_entry.update({
                        "Article Code": art_code, "Indent/Local": ind_loc, 
                        "RP Type_Input": rpt_in, "Exp Range": exp_range,
                        "On Show Date": osd_in, "Exp DC Delivery Date": dc_in or (osd_in - timedelta(days=10)), 
                        "Agreed Ship Date": ship_in if ind_loc == "Indent" else None,
                        "POG Review ID": pog_id, "Group ID": grp_id or "None"
                    })
                    st.session_state.ca_staging = pd.concat([st.session_state.ca_staging, pd.DataFrame([new_entry])], ignore_index=True)

    with tab_bulk:
        csv_template = pd.DataFrame(columns=CA_TEMPLATE_COLS).to_csv(index=False).encode('utf-8')
        st.download_button("📥 Download Template", data=csv_template, file_name="bulk_template.csv")
        up_file = st.file_uploader("Upload CSV", type="csv")
        if up_file and st.button("Process Bulk Upload"):
            df_up = pd.read_csv(up_file)
            for _, row in df_up.iterrows():
                entry = {col: None for col in EXPECTED_COLUMNS}
                master = lookup_master_data(row['Article Code'])
                if master: 
                    entry.update(master)
                    entry['Indent/Local_Master'] = master.get('Indent/Local')
                entry.update(row.to_dict())
                st.session_state.ca_staging = pd.concat([st.session_state.ca_staging, pd.DataFrame([entry])], ignore_index=True)

    if not st.session_state.ca_staging.empty:
        st.subheader("📋 Verification Staging Area")
        edited = st.data_editor(st.session_state.ca_staging, use_container_width=True)
        
        # --- CA ALIGNMENT ALERTS ---
        for i, r in edited.iterrows():
            if float(r.get('Exp Range', 0)) > float(r.get('Stores Ranged', 0) or 0) * 1.1:
                st.warning(f"⚠️ **{r['Article Code']}**: Stores Ranging Gap. Status: Awaiting Ranging.")
            if str(r.get('RP Type_Input', '')).strip() != str(r.get('RP Type', '')).strip() and pd.notna(r.get('RP Type')):
                st.error(f"❌ **{r['Article Code']}**: RP Type Mismatch! Input: {r['RP Type_Input']} vs Master: {r['RP Type']}.")
            if str(r.get('Indent/Local_Master', '')).strip() != "" and str(r.get('Indent/Local', '')).strip() != str(r.get('Indent/Local_Master', '')).strip():
                st.error(f"❌ **{r['Article Code']}**: Origin Mismatch! Input: {r['Indent/Local']} vs Master: {r['Indent/Local_Master']}.")

        if st.button("Final Submit Verified Articles", type="primary"):
            final = edited.copy()
            for i, r in final.iterrows(): 
                final.at[i, 'Commercial_Done'] = True
            st.session_state.master_db = pd.concat([st.session_state.master_db, final], ignore_index=True)
            st.session_state.master_db = update_workflow_status(st.session_state.master_db)
            st.session_state.ca_staging = pd.DataFrame(columns=EXPECTED_COLUMNS)
            st.rerun()

# ==========================================
# 6. ROLE: MERCH PLANNER (MP)
# ==========================================
elif role == "Merch Planner (MP)":
    st.header("📊 Merch Planning Enrichment")
    st.session_state.master_db = update_workflow_status(st.session_state.master_db)
    df_mp = st.session_state.master_db[st.session_state.master_db['Workflow Status'].isin(["Awaiting MP Action", "Awaiting Forecast Alignment"])].copy()
    if df_mp.empty: 
        st.info("No articles awaiting MP action.")
    else:
        st.write("Mandatory: ROS and Period (even for Self Likeline). Likeline mandatory if not Self Likeline.")
        edited_mp = st.data_editor(
            df_mp, 
            column_order=["Article Code", "Description", "Self Likeline", "Likeline", "ROS", "ROS Period", "Act ROS", "Workflow Status"], 
            column_config={
                "Self Likeline": st.column_config.CheckboxColumn("Self Likeline?"),
                "ROS Period": st.column_config.SelectboxColumn("ROS Period", options=["6m", "13w"]),
                "Act ROS": st.column_config.NumberColumn("Master Act ROS", disabled=True)
            },
            disabled=["Article Code", "Description", "Workflow Status", "Act ROS"], 
            use_container_width=True
        )
        if st.button("Submit Planning Data"):
            errs = []
            for idx, r in edited_mp.iterrows():
                # Self Likeline mandates ROS but Likeline becomes optional
                if pd.isna(r['ROS']) or pd.isna(r['ROS Period']):
                    errs.append(f"Art {r['Article Code']}: ROS and ROS Period are mandatory.")
                if not r['Self Likeline'] and pd.isna(r['Likeline']):
                    errs.append(f"Art {r['Article Code']}: Likeline required if not Self Likeline.")
                
                if not errs:
                    st.session_state.master_db.at[idx, 'Self Likeline'] = r['Self Likeline']
                    st.session_state.master_db.at[idx, 'Likeline'] = r['Likeline']
                    st.session_state.master_db.at[idx, 'ROS'] = r['ROS']
                    st.session_state.master_db.at[idx, 'ROS Period'] = r['ROS Period']
                    st.session_state.master_db.at[idx, 'Merch_Done'] = True
            if errs: 
                for e in errs: st.error(e)
            else:
                st.session_state.master_db = update_workflow_status(st.session_state.master_db)
                st.rerun()

# ==========================================
# 7. ROLE: SALES PLANNING (SP)
# ==========================================
elif role == "Sales Planning (SP)":
    st.header("📈 Sales Planning: Alignment Check")
    st.session_state.master_db = update_workflow_status(st.session_state.master_db)
    
    mask = st.session_state.master_db['Workflow Status'].isin(["Awaiting Sales Planning", "Awaiting Forecast Alignment"])
    df_sp = st.session_state.master_db.loc[mask].copy()
    
    if df_sp.empty: 
        st.info("No articles awaiting Sales Planning review.")
    else:
        st.write("Review forecast data against master actuals. Alignment is required to progress.")
        df_sp['Approve Alignment'] = False
        
        # Restored Self Likeline to the column order
        edited_sp = st.data_editor(
            df_sp, 
            column_order=[
                "Article Code", 
                "Description", 
                "Self Likeline", # Restored context flag
                "Likeline",      
                "ROS", 
                "ROS Period",    
                "Act ROS", 
                "Workflow Status", 
                "Approve Alignment"
            ], 
            column_config={
                "Self Likeline": st.column_config.CheckboxColumn("Self?", disabled=True),
                "Approve Alignment": st.column_config.CheckboxColumn("Confirm Alignment"),
                "Act ROS": st.column_config.NumberColumn("Master Act ROS", disabled=True),
                "Workflow Status": st.column_config.TextColumn("Status", disabled=True)
            },
            # Keep all historical/input fields read-only for SP
            disabled=[
                "Article Code", "Description", "Self Likeline", 
                "Likeline", "ROS", "ROS Period", "Act ROS", "Workflow Status"
            ], 
            use_container_width=True
        )
        
        if st.button("Confirm Sales Planning Complete"):
            for idx, r in edited_sp.iterrows():
                if r['Approve Alignment']:
                    if r['Workflow Status'] == "Awaiting Forecast Alignment":
                        st.warning(f"Article {r['Article Code']} remains blocked by the 10% tolerance gate.")
                    else:
                        st.session_state.master_db.at[idx, 'Sales_Done'] = True
            
            st.session_state.master_db = update_workflow_status(st.session_state.master_db)
            st.rerun()




elif role in ["Merch Manager", "Supply Manager", "Head of Merch"]:
    st.header(f"⚖️ Management Approval: {role}")
    st.session_state.master_db = update_workflow_status(st.session_state.master_db)
    
    # Filter based on authority level
    if role == "Head of Merch":
        mask = st.session_state.master_db['Workflow Status'] == "Awaiting Head of Merch Approval"
    else:
        mask = st.session_state.master_db['Workflow Status'].str.contains("Awaiting Manager Approval", na=False)
    
    df_app = st.session_state.master_db[mask].copy()

    if df_app.empty:
        st.info(f"No articles currently awaiting {role} approval.")
    else:
        st.write(f"Logged in as: **{role}**. Check the box to authorize stock risk.")
        df_app['Grant Approval'] = False
        
        # --- ENHANCED COLUMN ORDER FOR CONTEXT ---
        cols_to_show = [
            "Article Code", 
            "Description", 
            "Act ROS",           # Added for Head of Merch context
            "ROS Period",    # Added for Head of Merch context
            "MOQ Val", 
            "Workflow Status", 
            "Grant Approval"
        ]
        
        # Add Manager tracking columns if applicable
        if role in ["Merch Manager", "Supply Manager"]:
            cols_to_show.insert(4, "MerchMgr_Approved")
            cols_to_show.insert(5, "SupplyMgr_Approved")

        edited_app = st.data_editor(
            df_app,
            column_order=cols_to_show,
            column_config={
                "Grant Approval": st.column_config.CheckboxColumn("Approve Risk?"),
                "ROS": st.column_config.NumberColumn("Expected ROS", format="%.2f", disabled=True),
                "MOQ Val": st.column_config.NumberColumn("MOQ Value", disabled=True),
                "MerchMgr_Approved": st.column_config.CheckboxColumn("Merch Mgr", disabled=True),
                "SupplyMgr_Approved": st.column_config.CheckboxColumn("Supply Mgr", disabled=True),
            },
            disabled=[c for c in cols_to_show if c != "Grant Approval"],
            use_container_width=True,
            key=f"app_editor_{role}"
        )

        if st.button("Submit My Decision", type="primary"):
            for idx, r in edited_app.iterrows():
                if r['Grant Approval']:
                    if role == "Head of Merch":
                        st.session_state.master_db.at[idx, 'HeadMerch_Approved'] = True
                    elif role == "Merch Manager":
                        st.session_state.master_db.at[idx, 'MerchMgr_Approved'] = True
                    elif role == "Supply Manager":
                        st.session_state.master_db.at[idx, 'SupplyMgr_Approved'] = True
            
            st.session_state.master_db = update_workflow_status(st.session_state.master_db)
            st.success("Decision recorded.")
            st.rerun()

# ==========================================
# 8. ROLE: BWA / CATEGORY (SOURCING)
# ==========================================
elif role == "BWA / Category":
    st.header("🚢 Sourcing & MOQ Management")
    st.session_state.master_db = update_workflow_status(st.session_state.master_db)
    
    df_bwa = st.session_state.master_db[st.session_state.master_db['Workflow Status'] == "Awaiting BWA Action"].copy()
    
    if df_bwa.empty: 
        st.info("No Indent articles currently awaiting sourcing.")
    else:
        st.error("🚨 All fields (POL, Lead Time, MOQ Type, Scope, and Value) are MANDATORY before submission.")
        
        df_bwa['Submit Sourcing'] = False
        
        edited_bwa = st.data_editor(
            df_bwa,
            column_order=[
                "Article Code", "Description", "Vendor", "POL", 
                "Production Lead Time", "MOQ Type", "MOQ Scope", 
                "MOQ Val", "Grouping ID", "Submit Sourcing"
            ],
            column_config={
                "MOQ Type": st.column_config.SelectboxColumn("MOQ Type", options=["Value", "Quantity"]),
                "MOQ Scope": st.column_config.SelectboxColumn("MOQ Scope", options=["Per Article", "National", "Vendor", "Style"]),
                "Submit Sourcing": st.column_config.CheckboxColumn("Confirm Sourcing Complete"),
                "Vendor": st.column_config.TextColumn("Vendor", disabled=True),
                # Forces these columns to be numeric in the UI
                "Production Lead Time": st.column_config.NumberColumn("Lead Time", min_value=1),
                "MOQ Val": st.column_config.NumberColumn("MOQ Value", min_value=1)
            },
            disabled=["Article Code", "Description", "Vendor"],
            use_container_width=True,
            key="bwa_editor"
        )
        
        if st.button("Submit Sourcing Data", type="primary"):
            success_count = 0
            error_list = []
            
            for idx, row in edited_bwa.iterrows():
                if row['Submit Sourcing']:
                    # CONVERSION & VALIDATION
                    missing_fields = []
                    
                    # Safely convert to float/int to avoid TypeError
                    try:
                        lead_time = float(row['Production Lead Time']) if pd.notna(row['Production Lead Time']) else 0
                        moq_val = float(row['MOQ Val']) if pd.notna(row['MOQ Val']) else 0
                    except ValueError:
                        lead_time, moq_val = 0, 0

                    if pd.isna(row['POL']) or str(row['POL']).strip() == "": missing_fields.append("POL")
                    if lead_time <= 0: missing_fields.append("Lead Time")
                    if pd.isna(row['MOQ Type']) or str(row['MOQ Type']).strip() == "" or row['MOQ Type'] == "None": missing_fields.append("MOQ Type")
                    if pd.isna(row['MOQ Scope']) or str(row['MOQ Scope']).strip() == "" or row['MOQ Scope'] == "None": missing_fields.append("MOQ Scope")
                    if moq_val <= 0: missing_fields.append("MOQ Value")
                    
                    if missing_fields:
                        error_list.append(f"❌ Article {row['Article Code']} missing: {', '.join(missing_fields)}")
                    else:
                        # Writing to master database
                        st.session_state.master_db.at[idx, 'POL'] = row['POL']
                        st.session_state.master_db.at[idx, 'Production Lead Time'] = lead_time
                        st.session_state.master_db.at[idx, 'MOQ Type'] = row['MOQ Type']
                        st.session_state.master_db.at[idx, 'MOQ Scope'] = row['MOQ Scope']
                        st.session_state.master_db.at[idx, 'MOQ Val'] = moq_val
                        st.session_state.master_db.at[idx, 'Grouping ID'] = row['Grouping ID']
                        st.session_state.master_db.at[idx, 'BWA_Done'] = True
                        success_count += 1
            
            if error_list:
                for error in error_list: st.error(error)
            
            if success_count > 0:
                st.session_state.master_db = update_workflow_status(st.session_state.master_db)
                st.success(f"✅ Successfully submitted {success_count} articles.")
                st.rerun()

# ==========================================
# 9. ROLE: SUPPLY PLANNING (SUP)
# ==========================================
elif role == "Supply Planning (SUP)":
    st.header("⚙️ Technical Setup Checklist")
    st.session_state.master_db = update_workflow_status(st.session_state.master_db)
    df_sup = st.session_state.master_db[st.session_state.master_db['Workflow Status'] == "Awaiting Supply Planning"].copy()
    if df_sup.empty: 
        st.info("No articles ready for technical setup.")
    else:
        for i, r in df_sup.iterrows():
            with st.expander(f"⚙️ Setup: {r['Article Code']} - {r['Description']}", expanded=True):
                col_ctx1, col_ctx2 = st.columns(2)
                with col_ctx1: 
                    st.write(f"**Vendor:** {r['Vendor']} | **Origin:** {r['Indent/Local']}")
                    st.write(f"**MOQ Type:** {r['MOQ Type']} | **MOQ Value:** {r['MOQ Val']}")
                with col_ctx2: 
                    st.write(f"**Grouping:** {r['Grouping ID'] or 'N/A'}")
                    st.write(f"**Risk:** {r['Risk Flags']}")
                st.divider()
                c1, c2 = st.columns(2)
                np = c1.checkbox("NP Profile Built", key=f"np_{i}", value=bool(r['NP Built']))
                ibr = c1.checkbox("03 IBR Set", key=f"ibr_{i}", value=bool(r['IBR Set']))
                dd = c2.checkbox("Dep Demand", key=f"dd_{i}", value=bool(r['Dep Demand']))
                moq_set = c2.checkbox("First MOQ Set", key=f"rc_{i}", value=bool(r['First MOQ']))
                po = st.text_input("Test PO*", key=f"po_{i}", value=str(r['Test PO']) if r['Test PO'] else "")
                if st.button("Complete Technical Finalization", key=f"btn_{i}"):
                    if po:
                        st.session_state.master_db.at[i, 'NP Built'] = np
                        st.session_state.master_db.at[i, 'IBR Set'] = ibr
                        st.session_state.master_db.at[i, 'Dep Demand'] = dd
                        st.session_state.master_db.at[i, 'First MOQ'] = moq_set
                        st.session_state.master_db.at[i, 'SP_Done'] = True
                        st.session_state.master_db.at[i, 'Test PO'] = po
                        st.session_state.master_db = update_workflow_status(st.session_state.master_db)
                        st.rerun()
                    else: st.error("Test PO is required.")

# ==========================================
# 10. DASHBOARD & ALL SUBMISSIONS
# ==========================================
elif role == "Dashboard":
    st.header("🚀 Tracker Dashboard")
    df = update_workflow_status(st.session_state.master_db)
    
    if df.empty:
        st.warning("No data available to generate a summary.")
    else:
        # --- 1. DEFINE FILTERS ONCE (Applies to both tabs) ---
        st.subheader("🔍 Advanced Drill-down Filters")
        
        r1c1, r1c2, r1c3, r1c4 = st.columns(4)
        sel_cat_mgr = r1c1.selectbox("Category Manager:", ["All"] + sorted(df["Category Manager"].dropna().unique().tolist()))
        sel_merch = r1c2.selectbox("Merch Planner:", ["All"] + sorted(df["Merch Planner"].dropna().unique().tolist()))
        sel_sales = r1c3.selectbox("Sales Planner:", ["All"] + sorted(df["Sales Planner"].dropna().unique().tolist()))
        sel_supply = r1c4.selectbox("Supply Planner:", ["All"] + sorted(df["Supply Planner"].dropna().unique().tolist()))
        
        r2c1, r2c2, r2c3, r2c4 = st.columns(4)
        sel_ca = r2c1.selectbox("Category Assistant:", ["All"] + sorted(df["Category Assistant"].dropna().unique().tolist()))
        sel_universe = r2c2.selectbox("Category (Universe):", ["All"] + sorted(df["Universe"].dropna().unique().tolist()))
        sel_pog = r2c3.selectbox("POG Review ID:", ["All"] + sorted(df["POG Review ID"].dropna().unique().tolist()))
        
        min_date = df["On Show Date"].min() if not df["On Show Date"].dropna().empty else date.today()
        max_date = df["On Show Date"].max() if not df["On Show Date"].dropna().empty else date.today() + timedelta(days=365)
        sel_osd = r2c4.date_input("On Show Date Range:", value=(min_date, max_date))

        # --- 2. CREATE chart_df (The Filtered Data Source) ---
        chart_df = df.copy()
        if sel_cat_mgr != "All": chart_df = chart_df[chart_df["Category Manager"] == sel_cat_mgr]
        if sel_merch != "All": chart_df = chart_df[chart_df["Merch Planner"] == sel_merch]
        if sel_sales != "All": chart_df = chart_df[chart_df["Sales Planner"] == sel_sales]
        if sel_supply != "All": chart_df = chart_df[chart_df["Supply Planner"] == sel_supply]
        if sel_ca != "All": chart_df = chart_df[chart_df["Category Assistant"] == sel_ca]
        if sel_universe != "All": chart_df = chart_df[chart_df["Universe"] == sel_universe]
        if sel_pog != "All": chart_df = chart_df[chart_df["POG Review ID"] == sel_pog]
        
        if isinstance(sel_osd, tuple) and len(sel_osd) == 2:
            chart_df = chart_df[(chart_df["On Show Date"] >= sel_osd[0]) & (chart_df["On Show Date"] <= sel_osd[1])]

        st.divider()

        # --- 3. DISPLAY TABS ---
        tab1, tab2 = st.tabs(["📊 Management Summary", "📋 Personal Article Progress"])

        with tab1:
            # --- KPI METRICS ---
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Total Articles", len(chart_df))
            
            block_mask = chart_df['Workflow Status'].str.contains("Alignment|Ranging|Creation", na=False)
            m2.metric("System Blockers", len(chart_df[block_mask]), delta="- Warning", delta_color="inverse")
            
            risk_mask = chart_df['Risk Flags'] != "Clear"
            m3.metric("Critical Risks", len(chart_df[risk_mask]), delta="Check Flags", delta_color="off")
            
            avg_ros = chart_df["Act ROS"].mean() if not chart_df.empty else 0
            m4.metric("Avg Act ROS", round(avg_ros, 2))

            st.divider()

            # --- VISUALIZATIONS ---
            c1, c2 = st.columns(2)
            with c1:
                st.subheader("Articles by Status")
                status_fig = px.bar(chart_df['Workflow Status'].value_counts().reset_index(), 
                                    x='Workflow Status', y='count', color='Workflow Status', template="plotly_white")
                st.plotly_chart(status_fig, use_container_width=True)
                
            with c2:
                st.subheader("Planner Workload")
                planner_fig = px.bar(chart_df['Merch Planner'].value_counts().reset_index(),
                                     x='Merch Planner', y='count', title="Articles per Merch Planner")
                st.plotly_chart(planner_fig, use_container_width=True)

            st.divider()

            # --- DETAILED BLOCKER LIST ---
            st.subheader("🚨 Specific Alignment Blockers & Root Causes")
            blocker_statuses = ["Awaiting Forecast Alignment", "Awaiting Master Data Alignment", 
                                "Awaiting Head of Merch Approval", "Awaiting Manager Approval"]
            
            # Filter the list based on the statuses
            blockers = chart_df[chart_df['Workflow Status'].str.contains('|'.join(blocker_statuses), na=False)]
            
            if not blockers.empty:
                st.error(f"Action Required: {len(blockers)} articles are currently blocked.")
                st.dataframe(blockers[["Article Code", "Description", "Workflow Status", "Blocker Reason", "Merch Planner", "Sales Planner"]], 
                             use_container_width=True, hide_index=True)
            else:
                st.success("No critical alignment blockers found for the selected filters.")

        with tab2:
            st.subheader("📋 Personal Article Progress Summary")
            
            if chart_df.empty:
                st.info("No articles found matching the current filters.")
            else:
                # Main summary table for quick review
                summary_cols = [
                    "Article Code", "Description", "Workflow Status", 
                    "Blocker Reason", "On Show Date", "Risk Flags"
                ]
                
                st.dataframe(
                    chart_df[summary_cols], 
                    use_container_width=True, 
                    hide_index=True
                )
                
                st.divider()
                st.subheader("🕰️ Article Status Timelines")
                st.write("Select an article below to view its full historical journey.")
                
                # Dropdown to pick an article for the timeline view
                article_options = chart_df.apply(
                    lambda x: f"{x['Article Code']} - {x['Description']}", axis=1
                ).tolist()
                
                selected_art_text = st.selectbox("Search Article for Timeline:", article_options)
                
                if selected_art_text:
                    # Extract the code from the selection
                    sel_code = selected_art_text.split(" - ")[0]
                    sel_row = chart_df[chart_df["Article Code"].astype(str) == str(sel_code)].iloc[0]
                    
                    # Retrieve the Ledger
                    history = sel_row.get("Status_History")
                    
                    if isinstance(history, dict) and history:
                        # Convert dictionary to a sorted list for the timeline
                        # We sort by the timestamp value to show the journey in order
                        sorted_history = sorted(history.items(), key=lambda x: x[1])
                        
                        # Create the Visual Timeline
                        for status, timestamp in sorted_history:
                            with st.container(border=True):
                                c1, c2 = st.columns([1, 3])
                                c1.caption(f"📅 {timestamp}")
                                c2.write(f"**{status}**")
                                
                                # Add a "Check" icon if it is a past status, or "Current" for the latest
                                if status == sel_row["Workflow Status"]:
                                    st.info("📍 Currently at this stage")
                    else:
                        st.warning("No historical data available for this article yet.")
            
elif role == "All Submissions":
    st.header("📝 Global Editor")
    edited = st.data_editor(st.session_state.master_db, disabled=SYSTEM_FIELDS, use_container_width=True)
    if st.button("💾 Save All Changes"): 
        st.session_state.master_db = update_workflow_status(edited)
        st.rerun()