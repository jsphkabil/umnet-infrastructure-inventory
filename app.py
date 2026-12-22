import os
import csv
import io
from flask import Flask, render_template, request, redirect, url_for, jsonify, Response
from sqlalchemy import text
from models import db, EquipmentModel, PhysicalAllocation, SerialNumber

app = Flask(__name__)
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///netinfra_warehouse.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db.init_app(app)

def fix_legacy_sqlite_unique_constraint():
    """Detect and repair legacy SQLite table schema including location_id NULL constraints."""
    try:
        columns_info = db.session.execute(text("PRAGMA table_info(serial_numbers);")).fetchall()
        column_names = [col[1] for col in columns_info]
        
        if 'is_shipped' not in column_names:
            db.session.execute(text("ALTER TABLE serial_numbers ADD COLUMN is_shipped BOOLEAN NOT NULL DEFAULT 0;"))
            db.session.commit()

        if 'shipped_destination' not in column_names:
            db.session.execute(text("ALTER TABLE serial_numbers ADD COLUMN shipped_destination VARCHAR(120);"))
            db.session.commit()

        schema_info = db.session.execute(text("SELECT sql FROM sqlite_master WHERE type='table' AND name='serial_numbers'")).scalar()
        if schema_info and ('NOT NULL' in schema_info.upper() and 'LOCATION_ID' in schema_info.upper()):
            db.session.execute(text("CREATE TABLE IF NOT EXISTS serial_numbers_backup AS SELECT * FROM serial_numbers;"))
            db.session.execute(text("DROP TABLE serial_numbers;"))
            db.session.commit()
            
            db.create_all()
            
            db.session.execute(text("""
                INSERT INTO serial_numbers (id, serial_code, is_shipped, shipped_destination, model_id, location_id)
                SELECT id, serial_code, is_shipped, shipped_destination, model_id, location_id FROM serial_numbers_backup;
            """))
            db.session.execute(text("DROP TABLE serial_numbers_backup;"))
            db.session.commit()
    except Exception as e:
        db.session.rollback()
        print(f"Migration notice: {e}")

def seed_database_if_empty():
    """Seed initial database records if equipment matrix is empty."""
    if EquipmentModel.query.count() == 0:
        cisco = EquipmentModel(model_name="Cisco Catalyst 9300 48P", sku="CISCO-C9300-48P")
        juniper = EquipmentModel(model_name="Juniper EX3300 24T", sku="JNPR-EX3300-24T")
        
        db.session.add_all([cisco, juniper])
        db.session.commit()
        
        loc1 = PhysicalAllocation(model_id=cisco.id, container_id="PALLET-04", container_type="Pallet Array", quantity=2)
        loc2 = PhysicalAllocation(model_id=cisco.id, container_id="SHELF-B3", container_type="Storage Shelf", quantity=1)
        loc3 = PhysicalAllocation(model_id=juniper.id, container_id="SHELF-B3", container_type="Storage Shelf", quantity=2)
        
        db.session.add_all([loc1, loc2, loc3])
        db.session.commit()

        db.session.add_all([
            SerialNumber(serial_code="C9300-P04-01", model_id=cisco.id, location_id=loc1.id),
            SerialNumber(serial_code="C9300-P04-02", model_id=cisco.id, location_id=loc1.id),
            SerialNumber(serial_code="C9300-SB3-01", model_id=cisco.id, location_id=loc2.id),
            SerialNumber(serial_code="EX3300-SB3-01", model_id=juniper.id, location_id=loc3.id),
            SerialNumber(serial_code="EX3300-SB3-02", model_id=juniper.id, location_id=loc3.id),
        ])
        db.session.commit()

def format_serial(s):
    """Format a SerialNumber model instance into a dictionary."""
    return {
        'id': s.id,
        'serial_code': s.serial_code,
        'location_id': s.location_id,
        'container_id': s.location.container_id if s.location else 'Unassigned',
        'container_type': s.location.container_type if s.location else None
    }

def extract_brand(model_name):
    """Extract brand name from model name string (defaults to generic if absent)."""
    if not model_name:
        return "Generic / Other"
    parts = model_name.strip().split()
    return parts[0] if parts else "Generic / Other"

@app.route('/')
def dashboard():
    """Render main warehouse inventory dashboard."""
    catalog = EquipmentModel.query.all()
    selected_model = catalog[0] if catalog else None
    return render_template('dashboard.html', catalog=catalog, selected_model=selected_model)


@app.route('/api/model/<int:model_id>/locations', methods=['GET'])
def get_model_locations(model_id):
    """Retrieve physical allocation locations for a given equipment model."""
    model = EquipmentModel.query.get_or_404(model_id)
    allocations = []
    
    for alloc in model.allocations:
        if alloc.quantity <= 0:
            db.session.delete(alloc)
        else:
            allocations.append({
                'id': alloc.id,
                'container_id': alloc.container_id,
                'container_type': alloc.container_type,
                'quantity': alloc.quantity
            })
    db.session.commit()
    
    return jsonify({
        'model_name': model.model_name,
        'global_total': model.global_total,
        'allocations': allocations
    })


@app.route('/api/allocation/<int:alloc_id>/serials', methods=['GET'])
def get_allocation_serials(alloc_id):
    """Fetch all active serial numbers associated with a specific allocation container."""
    serials = SerialNumber.query.filter_by(location_id=alloc_id, is_shipped=False).all()
    return jsonify({
        'success': True, 
        'serials': [format_serial(s) for s in serials]
    })

@app.route('/api/serials/search', methods=['GET'])
def search_serial():
    """Search registered serial numbers by barcode, model, SKU, or shipped location."""
    query = request.args.get('q', '').strip()
    include_shipped = request.args.get('include_shipped', 'false').lower() == 'true'

    if not query:
        return jsonify({'success': True, 'results': []})

    from sqlalchemy import or_
    q_filter = f"%{query}%"
    
    # Join EquipmentModel so we can match against model_name or sku too
    base_query = SerialNumber.query.join(EquipmentModel)
    
    if not include_shipped:
        base_query = base_query.filter(SerialNumber.is_shipped == False)

    serials = base_query.filter(
        or_(
            SerialNumber.serial_code.ilike(q_filter),
            SerialNumber.shipped_destination.ilike(q_filter),
            EquipmentModel.model_name.ilike(q_filter),
            EquipmentModel.sku.ilike(q_filter)
        )
    ).all()

    results = []
    for s in serials:
        if s.is_shipped:
            loc_display = s.shipped_destination if s.shipped_destination else "SHIPPED"
        else:
            loc_display = s.location.container_id if s.location else 'Unassigned'

        results.append({
            'serial_id': s.id,
            'serial_code': s.serial_code,
            'model_id': s.model_id,
            'model_name': s.model.model_name if s.model else 'Unknown',
            'sku': s.model.sku if s.model else 'N/A',
            'is_shipped': s.is_shipped,
            'container_id': loc_display,
            'container_type': s.location.container_type if s.location else None
        })

    return jsonify({'success': True, 'results': results})


@app.route('/api/allocation/<int:alloc_id>/update', methods=['POST'])
def update_quantity(alloc_id):
    """Increment or decrement staged quantity, support container relocation, and sync serials."""
    data = request.get_json() or {}
    action = data.get('action')
    
    allocation = PhysicalAllocation.query.get_or_404(alloc_id)
    model_id = allocation.model_id
    
    if action == 'increment':
        raw_code = data.get('serial_code', '').strip().upper()
        if not raw_code or raw_code == '00000000':
            serial_code = '00000000'
        else:
            existing = SerialNumber.query.filter(
                SerialNumber.serial_code == raw_code,
                SerialNumber.serial_code != '00000000'
            ).first()
            if existing:
                return jsonify({'success': False, 'error': f'Serial number {raw_code} already exists!'}), 400
            serial_code = raw_code
        
        allocation.quantity += 1
        new_serial = SerialNumber(
            serial_code=serial_code,
            model_id=allocation.model_id,
            location_id=allocation.id
        )
        db.session.add(new_serial)
        db.session.commit()
        
        model_obj = db.session.get(EquipmentModel, model_id)
        new_global = model_obj.global_total if model_obj else 0
        
        return jsonify({
            'success': True, 
            'new_quantity': allocation.quantity,
            'new_global_total': new_global,
            'model_id': model_id
        })
        
    elif action == 'decrement':
        serial_id_to_remove = data.get('serial_id')
        relocated_container = data.get('relocated_container', '').strip().upper()
        is_outside_spares = bool(data.get('is_outside_spares', False))
        
        if allocation.quantity <= 0:
            return jsonify({'success': False, 'error': 'Quantity is already at zero.'}), 400
            
        allocation.quantity -= 1
        
        target_serial = None
        if serial_id_to_remove:
            target_serial = db.session.get(SerialNumber, serial_id_to_remove)
        else:
            target_serial = SerialNumber.query.filter_by(location_id=allocation.id, is_shipped=False).first()

        if target_serial:
            # If checkbox is checked OR destination is left blank -> Send to Shipped Manifest
            if is_outside_spares or not relocated_container:
                target_serial.is_shipped = True
                target_serial.location_id = None
                target_serial.shipped_destination = relocated_container if relocated_container else 'SHIPPED'
            else:
                # Internal relocation inside spares room
                target_alloc = PhysicalAllocation.query.filter_by(
                    model_id=model_id,
                    container_id=relocated_container
                ).first()
                if not target_alloc:
                    target_alloc = PhysicalAllocation(
                        model_id=model_id,
                        container_id=relocated_container,
                        container_type='Storage Shelf',
                        quantity=0
                    )
                    db.session.add(target_alloc)
                    db.session.flush()

                target_serial.location_id = target_alloc.id
                target_serial.is_shipped = False
                target_serial.shipped_destination = None
                target_alloc.quantity += 1

        if allocation.quantity <= 0:
            db.session.delete(allocation)

        db.session.commit()

        model_obj = db.session.get(EquipmentModel, model_id)
        new_global = model_obj.global_total if model_obj else 0

        return jsonify({
            'success': True, 
            'new_quantity': 0 if allocation.quantity <= 0 else allocation.quantity,
            'new_global_total': new_global,
            'model_id': model_id
        })

    return jsonify({'success': False, 'error': 'Invalid request parameters'}), 400

@app.route('/catalog/add', methods=['POST'])
def add_new_sku():
    """Register a new hardware model SKU entry in the catalog."""
    name = request.form.get('model_name')
    sku = request.form.get('sku').strip().upper() if request.form.get('sku') else None
    
    if name and sku:
        existing_model = EquipmentModel.query.filter_by(sku=sku).first()
        if existing_model:
            return redirect(url_for('dashboard'))
        
        new_model = EquipmentModel(model_name=name, sku=sku)
        db.session.add(new_model)
        db.session.commit()
        
    return redirect(url_for('dashboard'))


@app.route('/location/assign', methods=['POST'])
def assign_routing_destination():
    """Assign an equipment model to a physical container location."""
    model_id = request.form.get('active_model_id')
    container_id = request.form.get('container_id', '').strip().upper()
    container_type = request.form.get('container_type')
    try:
        initial_qty = int(request.form.get('initial_qty', 1))
    except ValueError:
        initial_qty = 1
    
    if model_id and container_id:
        existing = PhysicalAllocation.query.filter_by(model_id=model_id, container_id=container_id).first()
        
        target_alloc = existing
        if existing:
            existing.quantity += initial_qty
        else:
            target_alloc = PhysicalAllocation(
                model_id=model_id,
                container_id=container_id,
                container_type=container_type,
                quantity=initial_qty
            )
            db.session.add(target_alloc)
        
        db.session.commit()

        if initial_qty > 0:
            for _ in range(initial_qty):
                db.session.add(SerialNumber(
                    serial_code='00000000',
                    model_id=model_id,
                    location_id=target_alloc.id
                ))
            db.session.commit()
        
    return redirect(url_for('dashboard'))

@app.route('/api/container/<container_id>/items', methods=['GET'])
def get_container_items(container_id):
    """Retrieve all models and quantities assigned to a container."""
    allocations = PhysicalAllocation.query.filter_by(container_id=container_id).all()
    
    item_list = []
    for alloc in allocations:
        if alloc.quantity <= 0:
            db.session.delete(alloc)
        else:
            item_list.append({
                'alloc_id': alloc.id,
                'model_id': alloc.model_id,
                'model_name': alloc.hardware_profile.model_name,
                'sku': alloc.hardware_profile.sku,
                'quantity': alloc.quantity
            })
    db.session.commit()
    
    return jsonify({
        'container_id': container_id,
        'total_items': sum(item['quantity'] for item in item_list),
        'items': item_list
    })


@app.route('/api/container/<container_id>/delete', methods=['POST'])
def delete_container(container_id):
    """Purge a physical container and all associated allocations."""
    try:
        allocations = PhysicalAllocation.query.filter_by(container_id=container_id).all()
        for alloc in allocations:
            db.session.delete(alloc)
            
        db.session.commit()
        return jsonify({'success': True, 'message': f'Container {container_id} removed.'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/model/<int:model_id>/delete', methods=['POST'])
def delete_model(model_id):
    """Delete a hardware model catalog entry."""
    try:
        model = EquipmentModel.query.get_or_404(model_id)
        db.session.delete(model)
        db.session.commit()

        return jsonify({'success': True, 'message': 'Model profile removed.'})
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/containers/unique', methods=['GET'])
def get_unique_containers():
    """List distinct container identifiers registered in warehouse with non-zero units."""
    records = db.session.query(PhysicalAllocation.container_id).filter(PhysicalAllocation.quantity > 0).distinct().order_by(PhysicalAllocation.container_id).all()
    container_ids = [r[0] for r in records]
    return jsonify(container_ids)

@app.route('/api/serials/add', methods=['POST'])
def add_serial():
    """Register a new serial barcode to a specific container allocation."""
    data = request.get_json() or {}
    code = data.get('serial_code', '').strip().upper()
    if not code:
        code = '00000000'
        
    model_id = data.get('model_id')
    location_id = data.get('location_id')

    if not model_id or not location_id:
        return jsonify({'success': False, 'error': 'Missing model ID or location ID'}), 400

    if code != '00000000':
        existing = SerialNumber.query.filter(
            SerialNumber.serial_code == code,
            SerialNumber.serial_code != '00000000'
        ).first()
        if existing:
            return jsonify({'success': False, 'error': 'Serial number already exists!'}), 400

    allocation = PhysicalAllocation.query.get(location_id)
    if not allocation:
        return jsonify({'success': False, 'error': 'Allocation/Container not found'}), 404

    new_serial = SerialNumber(serial_code=code, model_id=model_id, location_id=location_id)
    allocation.quantity += 1
    
    db.session.add(new_serial)
    db.session.commit()

    model_obj = EquipmentModel.query.get(model_id)
    new_global = model_obj.global_total if model_obj else 0

    return jsonify({
        'success': True, 
        'serial': format_serial(new_serial),
        'model_id': model_id,
        'new_global_total': new_global
    })


@app.route('/api/serials/<int:serial_id>/delete', methods=['POST', 'DELETE'])
def delete_serial(serial_id):
    """Delete a serial number and update container quantity."""
    try:
        serial = SerialNumber.query.get_or_404(serial_id)
        alloc = serial.location
        model_id = serial.model_id
        
        if alloc and alloc.quantity > 0:
            alloc.quantity -= 1

        db.session.delete(serial)

        if alloc and alloc.quantity <= 0:
            db.session.delete(alloc)

        db.session.commit()

        model_obj = EquipmentModel.query.get(model_id)
        new_global = model_obj.global_total if model_obj else 0

        return jsonify({
            'success': True, 
            'message': 'Serial number deleted.',
            'model_id': model_id,
            'new_global_total': new_global
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500


@app.route('/api/model/<int:model_id>/serials', methods=['GET'])
def get_model_serials(model_id):
    """Get all active serial numbers assigned to a model."""
    serials = SerialNumber.query.filter_by(model_id=model_id, is_shipped=False).all()
    return jsonify({'success': True, 'serials': [format_serial(s) for s in serials]})


@app.route('/api/container/<container_id>/serials', methods=['GET'])
def get_container_serials(container_id):
    """Get all active serial numbers located inside a given container."""
    serials = SerialNumber.query.join(PhysicalAllocation).filter(
        PhysicalAllocation.container_id == container_id,
        SerialNumber.is_shipped == False
    ).all()
    return jsonify({'success': True, 'serials': [format_serial(s) for s in serials]})

@app.route('/api/export/csv', methods=['GET'])
def export_csv():
    """Export scoped inventory as a downloadable CSV/Excel file."""
    try:
        scope = request.args.get('scope', 'all').lower()
        model_id = request.args.get('model_id', type=int)
        container_id = request.args.get('container_id', '').strip().upper()

        headers, rows = build_export_rows(scope=scope, model_id=model_id, container_id=container_id)

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(headers)
        for r in rows:
            writer.writerow(r)

        filename = "network_spares_all.csv"
        if scope == 'model' and model_id:
            m = db.session.get(EquipmentModel, model_id)
            safe_sku = (m.sku if m else str(model_id)).replace('/', '_')
            filename = f"network_spares_model_{safe_sku}.csv"
        elif scope == 'container' and container_id:
            filename = f"network_spares_container_{container_id}.csv"
        elif scope == 'shipped':
            filename = "network_spares_shipped.csv"

        output.seek(0)
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment;filename={filename}"}
        )
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

def build_export_rows(scope='all', model_id=None, container_id=None):
    """Helper to gather inventory rows across all, model, container, or shipped scopes."""
    headers = ["Container Node", "Container Type", "Status", "Brand / Vendor", "Model Name", "SKU / Part Number", "Serial Code"]
    rows = []

    # 1. Active Spares Room Allocations
    if scope in ['all', 'model', 'container']:
        alloc_query = PhysicalAllocation.query.filter(PhysicalAllocation.quantity > 0)
        if scope == 'model' and model_id:
            alloc_query = alloc_query.filter_by(model_id=model_id)
        elif scope == 'container' and container_id:
            alloc_query = alloc_query.filter_by(container_id=container_id)

        allocations = alloc_query.order_by(PhysicalAllocation.container_id).all()

        for alloc in allocations:
            serials = SerialNumber.query.filter_by(location_id=alloc.id, is_shipped=False).all()
            model = alloc.hardware_profile
            brand = extract_brand(model.model_name if model else '')
            model_name = model.model_name if model else 'Unknown Model'
            sku = model.sku if model else 'N/A'

            for s in serials:
                code = s.serial_code if s.serial_code and s.serial_code.strip() else '00000000'
                rows.append([
                    alloc.container_id,
                    alloc.container_type or 'Storage Shelf',
                    "In Spares Room",
                    brand,
                    model_name,
                    sku,
                    code
                ])

            remaining_qty = max(0, alloc.quantity - len(serials))
            for _ in range(remaining_qty):
                rows.append([
                    alloc.container_id,
                    alloc.container_type or 'Storage Shelf',
                    "In Spares Room",
                    brand,
                    model_name,
                    sku,
                    '00000000'
                ])

    # 2. Shipped / Outside Spares Room Devices (included only in 'all' and 'shipped')
    if scope in ['all', 'shipped']:
        shipped_serials = SerialNumber.query.filter_by(is_shipped=True).all()
        for s in shipped_serials:
            model = s.model
            brand = extract_brand(model.model_name if model else '')
            model_name = model.model_name if model else 'Unknown Model'
            sku = model.sku if model else 'N/A'
            dest = s.shipped_destination if s.shipped_destination else 'SHIPPED'
            code = s.serial_code if s.serial_code and s.serial_code.strip() else '00000000'

            rows.append([
                dest,
                "External / Shipped",
                "Shipped",
                brand,
                model_name,
                sku,
                code
            ])

    return headers, rows


@app.route('/api/export/google-sheets', methods=['POST'])
def export_google_sheets():
    """Export scoped inventory data for Google Sheets clipboard paste and CSV download."""
    try:
        data = request.get_json() or {}
        scope = data.get('scope', 'all').lower()
        model_id = data.get('model_id')
        container_id = (data.get('container_id') or '').strip().upper()

        if model_id is not None:
            model_id = int(model_id)

        headers, rows = build_export_rows(scope=scope, model_id=model_id, container_id=container_id)

        tsv_rows = ["\t".join(headers)]
        for r in rows:
            tsv_rows.append("\t".join(str(cell) for cell in r))
        tsv_content = "\n".join(tsv_rows)

        # Build query params for matching CSV download URL
        query_parts = [f"scope={scope}"]
        filename = "network_spares_all.csv"
        if scope == 'model' and model_id:
            query_parts.append(f"model_id={model_id}")
            m = db.session.get(EquipmentModel, model_id)
            safe_sku = (m.sku if m else str(model_id)).replace('/', '_')
            filename = f"network_spares_model_{safe_sku}.csv"
        elif scope == 'container' and container_id:
            query_parts.append(f"container_id={container_id}")
            filename = f"network_spares_container_{container_id}.csv"
        elif scope == 'shipped':
            filename = "network_spares_shipped.csv"

        csv_url = f"/api/export/csv?{'&'.join(query_parts)}"

        creds_file = os.environ.get('GOOGLE_SERVICE_ACCOUNT_FILE', 'service_account.json')
        if os.path.exists(creds_file):
            try:
                import gspread
                gc = gspread.service_account(filename=creds_file)
                sh = gc.create(f"Network Hardware Inventory ({scope.upper()})")
                worksheet = sh.get_worksheet(0)
                worksheet.update('A1', [headers] + rows)
                try:
                    worksheet.columns_auto_resize(0, len(headers))
                except Exception as resize_err:
                    print(f"Auto-resize info: {resize_err}")

                sh.share('', perm_type='anyone', role='reader')
                return jsonify({
                    'success': True,
                    'spreadsheet_url': sh.url,
                    'csv_download_url': csv_url,
                    'filename': filename,
                    'tsv_data': tsv_content,
                    'message': 'Exported successfully to Google Sheets.'
                })
            except Exception as gspread_err:
                print(f"GSpread integration info: {gspread_err}")

        return jsonify({
            'success': True,
            'is_fallback': True,
            'spreadsheet_url': 'https://sheets.new',
            'csv_download_url': csv_url,
            'filename': filename,
            'tsv_data': tsv_content,
            'message': 'Opening blank Google Sheet, copying data to clipboard, and downloading CSV.'
        })

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/serials/<int:serial_id>/update', methods=['POST'])
def update_serial(serial_id):
    """Update serial number code, shipped status/destination, or relocate device to a container."""
    data = request.get_json() or {}
    new_serial_code = data.get('serial_code', '').strip().upper()
    new_container_id = data.get('container_id', '').strip().upper()
    new_container_type = data.get('container_type', 'Storage Shelf').strip()
    is_shipped_payload = data.get('is_shipped')

    serial = SerialNumber.query.get_or_404(serial_id)
    old_alloc = serial.location
    model_id = serial.model_id

    # 1. Update Serial Code if provided and different
    if new_serial_code:
        if new_serial_code != '00000000' and new_serial_code != serial.serial_code:
            existing = SerialNumber.query.filter(
                SerialNumber.serial_code == new_serial_code,
                SerialNumber.id != serial_id
            ).first()
            if existing:
                return jsonify({'success': False, 'error': f'Serial number {new_serial_code} already exists!'}), 400
        serial.serial_code = new_serial_code

    # Determine target state: shipped vs in spares room
    target_is_shipped = bool(is_shipped_payload) if is_shipped_payload is not None else serial.is_shipped

    if target_is_shipped:
        # Device is (or remains) in Shipped Manifest
        if not serial.is_shipped and old_alloc:
            # Moving from spares room to shipped
            old_alloc.quantity -= 1
            if old_alloc.quantity <= 0:
                db.session.delete(old_alloc)

        serial.is_shipped = True
        serial.location_id = None
        serial.shipped_destination = new_container_id if new_container_id else 'SHIPPED'
        db.session.commit()
    else:
        # Device is in (or returning to) the Spares Room
        if not new_container_id:
            return jsonify({'success': False, 'error': 'Target storage container ID is required for spares room items.'}), 400

        # Returning from Shipped OR moving between containers
        if serial.is_shipped or not old_alloc or old_alloc.container_id != new_container_id:
            target_alloc = PhysicalAllocation.query.filter_by(
                model_id=model_id,
                container_id=new_container_id
            ).first()

            if not target_alloc:
                target_alloc = PhysicalAllocation(
                    model_id=model_id,
                    container_id=new_container_id,
                    container_type=new_container_type,
                    quantity=0
                )
                db.session.add(target_alloc)
                db.session.flush()

            serial.is_shipped = False
            serial.shipped_destination = None
            serial.location_id = target_alloc.id
            target_alloc.quantity += 1

            # Decrement old allocation quantity if it came from another spares room container
            if old_alloc:
                old_alloc.quantity -= 1

            db.session.commit()

            if old_alloc and old_alloc.quantity <= 0:
                alloc_to_delete = PhysicalAllocation.query.get(old_alloc.id)
                if alloc_to_delete and alloc_to_delete.quantity <= 0:
                    db.session.delete(alloc_to_delete)
                    db.session.commit()
        else:
            # Same container, check if container_type changed
            if old_alloc and new_container_type and old_alloc.container_type != new_container_type:
                old_alloc.container_type = new_container_type
            db.session.commit()

    model_obj = EquipmentModel.query.get(model_id)
    return jsonify({
        'success': True,
        'message': 'Serial record updated successfully.',
        'serial': format_serial(serial),
        'model_id': model_id,
        'new_global_total': model_obj.global_total if model_obj else 0
    })

@app.route('/api/import/csv', methods=['POST'])
def import_csv():
    """Import inventory records supporting Status column, deduplicated serial upserts, and ADD/SUBTRACT/REPLACE logic."""
    try:
        mode = request.form.get('mode', 'add').lower()
        csv_text = None

        if 'file' in request.files and request.files['file'].filename != '':
            file = request.files['file']
            filename_lower = file.filename.lower()
            if filename_lower.endswith(('.xlsx', '.xls')):
                return jsonify({
                    'success': False,
                    'error': 'Native .xlsx/.xls binary files cannot be parsed directly. Please save/export as .csv or copy-paste the cells directly from Excel/Google Sheets.'
                }), 400
            raw_bytes = file.read()
            if b'\x00' in raw_bytes[:1024] or raw_bytes.startswith(b'PK\x03\x04'):
                return jsonify({
                    'success': False,
                    'error': 'Binary spreadsheet detected. Please save as CSV (Comma delimited) or paste raw rows.'
                }), 400
            csv_text = raw_bytes.decode('utf-8-sig', errors='replace')
        elif request.is_json:
            data = request.get_json() or {}
            csv_text = data.get('csv_content', '')
            mode = data.get('mode', mode).lower()
        else:
            csv_text = request.form.get('csv_content', '')

        if not csv_text or not csv_text.strip():
            return jsonify({'success': False, 'error': 'No CSV or TSV data provided.'}), 400

        if mode not in ['add', 'subtract', 'replace']:
            return jsonify({'success': False, 'error': 'Invalid import mode specified.'}), 400

        if mode == 'replace':
            SerialNumber.query.delete()
            PhysicalAllocation.query.delete()
            EquipmentModel.query.delete()
            db.session.flush()

        sample = csv_text[:2048]
        delimiter = '\t' if '\t' in sample and sample.count('\t') > sample.count(',') else ','

        stream = io.StringIO(csv_text)
        reader = csv.reader(stream, delimiter=delimiter)

        headers = None
        rows_processed = 0
        items_added = 0
        items_updated = 0
        items_removed = 0

        model_cache = {}
        alloc_cache = {}
        serial_cache = {}

        def parse_is_shipped(status_str, container_str):
            s = (status_str or '').strip().lower()
            c = (container_str or '').strip().upper()
            if s in ['shipped', 'yes', 'true', 'outside', 'out', 'outside spares room', 'deployed', 'dispo']:
                return True
            if c in ['SHIPPED', 'DISPO', 'DEPLOYED']:
                return True
            return False

        def normalize_container_type(raw_type):
            t = (raw_type or '').strip().lower()
            if 'pallet' in t:
                return 'Pallet Array'
            return 'Storage Shelf'

        def get_or_create_alloc(model_id, container_id, container_type):
            alloc_key = (model_id, container_id)
            if alloc_key in alloc_cache:
                alloc = alloc_cache[alloc_key]
                # Ensure it wasn't deleted earlier in this batch
                if alloc in db.session:
                    return alloc

            alloc = PhysicalAllocation.query.filter_by(model_id=model_id, container_id=container_id).first()
            if not alloc:
                alloc = PhysicalAllocation(
                    model_id=model_id,
                    container_id=container_id,
                    container_type=normalize_container_type(container_type),
                    quantity=0
                )
                db.session.add(alloc)
                db.session.flush()
            alloc_cache[alloc_key] = alloc
            return alloc

        for row in reader:
            if not row or not any(cell.strip() for cell in row):
                continue

            row_str = " ".join(row).lower()
            if 'container' in row_str and ('model' in row_str or 'sku' in row_str):
                headers = [col.strip().lower() for col in row]
                continue

            container_id = "UNASSIGNED"
            container_type = "Storage Shelf"
            status_val = "In Spares Room"
            model_name = "Unknown Model"
            sku = "GENERIC-SKU"
            raw_serial_code = "00000000"

            if headers:
                col_map = {h: idx for idx, h in enumerate(headers)}
                for h_key, idx in col_map.items():
                    if idx < len(row):
                        val = row[idx].strip()
                        if 'container node' in h_key or 'container id' in h_key or h_key == 'container':
                            container_id = val or container_id
                        elif 'container type' in h_key or 'type' in h_key:
                            container_type = val or container_type
                        elif 'status' in h_key or 'shipped' in h_key or 'spares room' in h_key:
                            status_val = val or status_val
                        elif 'model name' in h_key or 'model' in h_key:
                            model_name = val or model_name
                        elif 'sku' in h_key or 'part number' in h_key:
                            sku = val or sku
                        elif 'serial' in h_key:
                            raw_serial_code = val or raw_serial_code
            else:
                # Positional fallback: 7-column export format vs 6-column legacy format
                if len(row) >= 7:
                    container_id = row[0].strip() or container_id
                    container_type = row[1].strip() or container_type
                    status_val = row[2].strip() or status_val
                    model_name = row[4].strip() or model_name
                    sku = row[5].strip() or sku
                    raw_serial_code = row[6].strip() or raw_serial_code
                else:
                    if len(row) >= 1: container_id = row[0].strip() or container_id
                    if len(row) >= 2: container_type = row[1].strip() or container_type
                    if len(row) >= 4: model_name = row[3].strip() or model_name
                    if len(row) >= 5: sku = row[4].strip() or sku
                    if len(row) >= 6: raw_serial_code = row[5].strip() or raw_serial_code

            sku = sku.upper()
            container_id = container_id.upper()
            final_sn = raw_serial_code.upper() if raw_serial_code else "00000000"
            row_is_shipped = parse_is_shipped(status_val, container_id)

            if mode in ['add', 'replace']:
                # 1. Resolve or create EquipmentModel
                if sku not in model_cache:
                    model = EquipmentModel.query.filter_by(sku=sku).first()
                    if not model:
                        model = EquipmentModel(model_name=model_name, sku=sku)
                        db.session.add(model)
                        db.session.flush()
                    model_cache[sku] = model
                else:
                    model = model_cache[sku]

                # 2. Check if a non-placeholder serial already exists (in DB or earlier in this sheet)
                existing_sn = None
                if final_sn != '00000000':
                    existing_sn = serial_cache.get(final_sn)
                    if not existing_sn:
                        existing_sn = SerialNumber.query.filter_by(serial_code=final_sn).first()

                if existing_sn:
                    # UPDATE EXISTING SERIAL (Last row in sheet wins)
                    old_alloc = existing_sn.location
                    if old_alloc and old_alloc.quantity > 0:
                        old_alloc.quantity -= 1

                    # Update model association if SKU changed
                    existing_sn.model_id = model.id

                    if row_is_shipped:
                        dest_label = container_id if container_id not in ['UNASSIGNED', ''] else 'SHIPPED'
                        existing_sn.is_shipped = True
                        existing_sn.location_id = None
                        existing_sn.shipped_destination = dest_label
                    else:
                        target_alloc = get_or_create_alloc(model.id, container_id, container_type)
                        existing_sn.is_shipped = False
                        existing_sn.shipped_destination = None
                        existing_sn.location_id = target_alloc.id
                        target_alloc.quantity += 1

                    serial_cache[final_sn] = existing_sn
                    items_updated += 1
                else:
                    # CREATE NEW SERIAL
                    if row_is_shipped:
                        dest_label = container_id if container_id not in ['UNASSIGNED', ''] else 'SHIPPED'
                        new_sn = SerialNumber(
                            serial_code=final_sn,
                            model_id=model.id,
                            location_id=None,
                            is_shipped=True,
                            shipped_destination=dest_label
                        )
                        db.session.add(new_sn)
                    else:
                        target_alloc = get_or_create_alloc(model.id, container_id, container_type)
                        new_sn = SerialNumber(
                            serial_code=final_sn,
                            model_id=model.id,
                            location_id=target_alloc.id,
                            is_shipped=False,
                            shipped_destination=None
                        )
                        db.session.add(new_sn)
                        target_alloc.quantity += 1

                    if final_sn != '00000000':
                        serial_cache[final_sn] = new_sn
                    items_added += 1

            elif mode == 'subtract':
                target_serial = None

                # Prefer exact serial match across database regardless of SKU drift
                if final_sn != '00000000':
                    target_serial = SerialNumber.query.filter_by(serial_code=final_sn, is_shipped=False).first()
                    if not target_serial:
                        target_serial = SerialNumber.query.filter_by(serial_code=final_sn, is_shipped=True).first()
                else:
                    model = EquipmentModel.query.filter_by(sku=sku).first()
                    if model:
                        alloc = PhysicalAllocation.query.filter_by(model_id=model.id, container_id=container_id).first()
                        if alloc:
                            target_serial = SerialNumber.query.filter_by(location_id=alloc.id, is_shipped=False).first()
                        if not target_serial:
                            target_serial = SerialNumber.query.filter_by(model_id=model.id, is_shipped=True).first()

                if target_serial:
                    if not target_serial.is_shipped:
                        old_alloc = target_serial.location
                        dest_label = container_id if container_id not in ['UNASSIGNED', ''] else 'SHIPPED'
                        target_serial.is_shipped = True
                        target_serial.location_id = None
                        target_serial.shipped_destination = dest_label

                        if old_alloc and old_alloc.quantity > 0:
                            old_alloc.quantity -= 1
                    else:
                        db.session.delete(target_serial)

                    items_removed += 1

            rows_processed += 1

        # Safeguard: Reconcile all allocation quantities against actual active serial counts and purge empty containers
        db.session.flush()
        for alloc in PhysicalAllocation.query.all():
            actual_count = SerialNumber.query.filter_by(location_id=alloc.id, is_shipped=False).count()
            if actual_count <= 0:
                db.session.delete(alloc)
            else:
                alloc.quantity = actual_count

        db.session.commit()

        if mode == 'subtract':
            msg = f'Subtract completed: {items_removed} units processed across {rows_processed} rows.'
        else:
            msg = f'Import completed ({mode.upper()}): {items_added} added, {items_updated} updated across {rows_processed} rows.'
        return jsonify({'success': True, 'message': msg})

    except Exception as e:
        db.session.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500

@app.route('/api/shipped/items', methods=['GET'])
def get_shipped_items():
    """Retrieve all serial numbers marked as shipped across all models."""
    shipped_serials = SerialNumber.query.filter_by(is_shipped=True).all()
    
    items = []
    for s in shipped_serials:
        items.append({
            'id': s.id,
            'serial_id': s.id,
            'serial_code': s.serial_code,
            'model_id': s.model_id,
            'model_name': s.model.model_name if s.model else 'Unknown Model',
            'sku': s.model.sku if s.model else 'N/A',
            'is_shipped': True,
            'container_id': s.shipped_destination if s.shipped_destination else 'SHIPPED'
        })
        
    return jsonify({
        'container_id': 'SHIPPED',
        'total_items': len(items),
        'serials': items
    })


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        fix_legacy_sqlite_unique_constraint()
        seed_database_if_empty()
    app.run(debug=True, port=5000)