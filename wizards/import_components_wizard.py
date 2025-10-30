# -*- coding: utf-8 -*-

from odoo import models, fields, api, _
from odoo.exceptions import UserError, ValidationError
import base64
import io
import logging

_logger = logging.getLogger(__name__)

try:
    import xlrd
    from xlrd import open_workbook
except ImportError:
    _logger.warning('xlrd library not found, Excel import will not work')
    xlrd = None

try:
    import openpyxl
    from openpyxl import load_workbook
except ImportError:
    _logger.warning('openpyxl library not found, Excel import will not work')
    openpyxl = None


class ImportComponentsWizard(models.TransientModel):
    _name = 'import.components.wizard'
    _description = 'Import Components and BOMs from Excel'

    pricing_id = fields.Many2one(
        'project.product.pricing',
        string='Pricing',
        required=True
    )
    product_id = fields.Many2one(
        'product.product',
        string='Product',
        required=True
    )
    excel_file = fields.Binary(
        string='Excel File',
        required=True,
        help='Upload Excel file with components and BOM data'
    )
    filename = fields.Char(string='Filename')
    
    import_type = fields.Selection([
        ('components_only', 'Components Only'),
        ('components_with_bom', 'Components with BOM Data'),
    ], string='Import Type', default='components_with_bom', required=True)
    
    notes = fields.Text(
        string='Instructions',
        default="""
Excel File Format Instructions:

Sheet 1: Components
Columns: Component Name | Quantity | Weight | Cost Price | BOM Code (optional)

Sheet 2: BOM Materials (optional)
Columns: BOM Code | Material Name | Quantity | Unit

Sheet 3: BOM Operations (optional)  
Columns: BOM Code | Operation Name | Workcenter | Duration (minutes)

Notes:
- Component Name must match existing products in Odoo
- Material Name must match existing products in Odoo
- Workcenter must exist in Odoo
- All quantities should be numeric
- Duration in minutes
        """,
        readonly=True
    )
    
    def action_import(self):
        self.ensure_one()
        
        if not self.excel_file:
            raise UserError(_('Please upload an Excel file!'))
        
        if not openpyxl and not xlrd:
            raise UserError(_('Excel library not installed. Please contact administrator.'))
        
        try:
            # Decode the file
            file_data = base64.b64decode(self.excel_file)
            
            # Try openpyxl first (for .xlsx files)
            if openpyxl:
                workbook = load_workbook(io.BytesIO(file_data), data_only=True)
                components_imported = self._import_with_openpyxl(workbook)
            elif xlrd:
                workbook = open_workbook(file_contents=file_data)
                components_imported = self._import_with_xlrd(workbook)
            else:
                raise UserError(_('No Excel library available!'))
            
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('Success'),
                    'message': _('%s components imported successfully!') % components_imported,
                    'type': 'success',
                    'sticky': False,
                }
            }
            
        except Exception as e:
            raise UserError(_('Error importing Excel file: %s') % str(e))
    
    def _import_with_openpyxl(self, workbook):
        """Import using openpyxl (for .xlsx files)"""
        components_data = []
        bom_materials = {}
        bom_operations = {}
        component_specifications = {}  # New: specifications data
        
        # Read Components Sheet
        if 'Components' in workbook.sheetnames:
            ws = workbook['Components']
            for row in ws.iter_rows(min_row=2, values_only=True):
                if not row[0]:  # Skip empty rows
                    continue
                
                component_name = row[0]
                quantity = float(row[1]) if row[1] else 1.0
                weight = float(row[2]) if row[2] else 0.0
                cost_price = float(row[3]) if row[3] else 0.0
                bom_code = row[4] if len(row) > 4 else None
                
                components_data.append({
                    'name': component_name,
                    'quantity': quantity,
                    'weight': weight,
                    'cost_price': cost_price,
                    'bom_code': bom_code,
                })
        
        # Read Specifications Sheet (NEW)
        if 'Specifications' in workbook.sheetnames:
            ws = workbook['Specifications']
            for row in ws.iter_rows(min_row=2, values_only=True):
                if not row[0]:  # Skip empty rows
                    continue
                
                component_name = row[0]
                spec_name = row[1]
                spec_value = row[2] if len(row) > 2 else None
                spec_notes = row[3] if len(row) > 3 else None
                
                if component_name not in component_specifications:
                    component_specifications[component_name] = []
                
                if spec_name and spec_value:
                    component_specifications[component_name].append({
                        'specification': spec_name,
                        'value': spec_value,
                        'notes': spec_notes,
                    })
        
        # Read BOM Materials Sheet
        if 'BOM Materials' in workbook.sheetnames and self.import_type == 'components_with_bom':
            ws = workbook['BOM Materials']
            for row in ws.iter_rows(min_row=2, values_only=True):
                if not row[0]:
                    continue
                
                bom_code = row[0]
                material_name = row[1]
                quantity = float(row[2]) if row[2] else 1.0
                unit = row[3] if len(row) > 3 else None
                
                if bom_code not in bom_materials:
                    bom_materials[bom_code] = []
                
                bom_materials[bom_code].append({
                    'material': material_name,
                    'quantity': quantity,
                    'unit': unit,
                })
        
        # Read BOM Operations Sheet
        if 'BOM Operations' in workbook.sheetnames and self.import_type == 'components_with_bom':
            ws = workbook['BOM Operations']
            for row in ws.iter_rows(min_row=2, values_only=True):
                if not row[0]:
                    continue
                
                bom_code = row[0]
                operation_name = row[1]
                workcenter_name = row[2] if len(row) > 2 else None
                duration = float(row[3]) if len(row) > 3 and row[3] else 0.0
                
                if bom_code not in bom_operations:
                    bom_operations[bom_code] = []
                
                bom_operations[bom_code].append({
                    'name': operation_name,
                    'workcenter': workcenter_name,
                    'duration': duration,
                })
        
        # Create components and BOMs
        return self._create_components_and_boms(components_data, bom_materials, bom_operations)
    
    def _import_with_xlrd(self, workbook):
        """Import using xlrd (for .xls files)"""
        components_data = []
        bom_materials = {}
        bom_operations = {}
        
        # Read Components Sheet
        try:
            ws = workbook.sheet_by_name('Components')
            for row_idx in range(1, ws.nrows):
                component_name = ws.cell_value(row_idx, 0)
                if not component_name:
                    continue
                
                quantity = float(ws.cell_value(row_idx, 1)) if ws.cell_value(row_idx, 1) else 1.0
                weight = float(ws.cell_value(row_idx, 2)) if ws.cell_value(row_idx, 2) else 0.0
                cost_price = float(ws.cell_value(row_idx, 3)) if ws.cell_value(row_idx, 3) else 0.0
                bom_code = ws.cell_value(row_idx, 4) if ws.ncols > 4 else None
                
                components_data.append({
                    'name': component_name,
                    'quantity': quantity,
                    'weight': weight,
                    'cost_price': cost_price,
                    'bom_code': bom_code,
                })
        except Exception as e:
            _logger.warning('Error reading Components sheet: %s', e)
        
        # Read BOM Materials Sheet
        if self.import_type == 'components_with_bom':
            try:
                ws = workbook.sheet_by_name('BOM Materials')
                for row_idx in range(1, ws.nrows):
                    bom_code = ws.cell_value(row_idx, 0)
                    if not bom_code:
                        continue
                    
                    material_name = ws.cell_value(row_idx, 1)
                    quantity = float(ws.cell_value(row_idx, 2)) if ws.cell_value(row_idx, 2) else 1.0
                    unit = ws.cell_value(row_idx, 3) if ws.ncols > 3 else None
                    
                    if bom_code not in bom_materials:
                        bom_materials[bom_code] = []
                    
                    bom_materials[bom_code].append({
                        'material': material_name,
                        'quantity': quantity,
                        'unit': unit,
                    })
            except Exception as e:
                _logger.warning('Error reading BOM Materials sheet: %s', e)
        
        # Read BOM Operations Sheet
        if self.import_type == 'components_with_bom':
            try:
                ws = workbook.sheet_by_name('BOM Operations')
                for row_idx in range(1, ws.nrows):
                    bom_code = ws.cell_value(row_idx, 0)
                    if not bom_code:
                        continue
                    
                    operation_name = ws.cell_value(row_idx, 1)
                    workcenter_name = ws.cell_value(row_idx, 2) if ws.ncols > 2 else None
                    duration = float(ws.cell_value(row_idx, 3)) if ws.ncols > 3 and ws.cell_value(row_idx, 3) else 0.0
                    
                    if bom_code not in bom_operations:
                        bom_operations[bom_code] = []
                    
                    bom_operations[bom_code].append({
                        'name': operation_name,
                        'workcenter': workcenter_name,
                        'duration': duration,
                    })
            except Exception as e:
                _logger.warning('Error reading BOM Operations sheet: %s', e)
        
        # Create components and BOMs
        return self._create_components_and_boms(components_data, bom_materials, bom_operations)
    
    def _create_components_and_boms(self, components_data, bom_materials, bom_operations, component_specifications=None):
        """Create component lines and BOMs"""
        if component_specifications is None:
            component_specifications = {}
        
        component_count = 0
        
        for comp_data in components_data:
            # Find product
            product = self.env['product.product'].search([
                '|', ('name', '=', comp_data['name']),
                ('default_code', '=', comp_data['name'])
            ], limit=1)
            
            if not product:
                _logger.warning('Product not found: %s', comp_data['name'])
                continue
            
            # Create component line
            component = self.env['project.product.component'].create({
                'pricing_id': self.pricing_id.id,
                'component_id': product.id,
                'quantity': comp_data['quantity'],
                'weight': comp_data['weight'],
                'cost_price': comp_data['cost_price'],
            })
            
            # Create specifications if provided
            if comp_data['name'] in component_specifications:
                self._create_specifications_for_component(
                    component,
                    component_specifications[comp_data['name']]
                )
            
            # Create BOM if requested
            bom_code = comp_data.get('bom_code')
            if bom_code and self.import_type == 'components_with_bom':
                bom = self._create_bom_for_component(
                    product,
                    bom_code,
                    bom_materials.get(bom_code, []),
                    bom_operations.get(bom_code, [])
                )
                if bom:
                    component.bom_id = bom.id
            
            component_count += 1
        
        return component_count
    
    def _create_specifications_for_component(self, component, specifications):
        """Create specification values for component"""
        for spec_data in specifications:
            # Find or create specification definition
            spec_def = self.env['component.specification.definition'].search([
                ('name', '=', spec_data['specification'])
            ], limit=1)
            
            if not spec_def:
                spec_def = self.env['component.specification.definition'].create({
                    'name': spec_data['specification'],
                    'code': spec_data['specification'].upper().replace(' ', '_'),
                })
            
            # Create specification value
            self.env['component.specification.value'].create({
                'pricing_component_id': component.id,
                'specification_id': spec_def.id,
                'value': spec_data['value'],
                'notes': spec_data.get('notes', ''),
            })
    
    def _create_bom_for_component(self, product, bom_code, materials, operations):
        """Create BOM with materials and operations"""
        try:
            # Check if BOM already exists
            existing_bom = self.env['mrp.bom'].search([
                ('product_id', '=', product.id),
                ('code', '=', bom_code)
            ], limit=1)
            
            if existing_bom:
                return existing_bom
            
            # Create BOM lines
            bom_lines = []
            for mat in materials:
                material_product = self.env['product.product'].search([
                    '|', ('name', '=', mat['material']),
                    ('default_code', '=', mat['material'])
                ], limit=1)
                
                if material_product:
                    bom_lines.append((0, 0, {
                        'product_id': material_product.id,
                        'product_qty': mat['quantity'],
                    }))
            
            # Create routing operations
            routing_lines = []
            for op in operations:
                workcenter = None
                if op.get('workcenter'):
                    workcenter = self.env['mrp.workcenter'].search([
                        ('name', '=', op['workcenter'])
                    ], limit=1)
                
                if workcenter or not op.get('workcenter'):
                    routing_lines.append((0, 0, {
                        'name': op['name'],
                        'workcenter_id': workcenter.id if workcenter else False,
                        'time_cycle_manual': op.get('duration', 0),
                    }))
            
            # Create BOM
            bom_vals = {
                'product_id': product.id,
                'product_tmpl_id': product.product_tmpl_id.id,
                'product_qty': 1.0,
                'type': 'normal',
                'code': bom_code,
                'bom_line_ids': bom_lines,
            }
            
            # Create routing if operations exist
            if routing_lines:
                routing = self.env['mrp.routing'].create({
                    'name': f'{product.name} - {bom_code}',
                    'operation_ids': routing_lines,
                })
                bom_vals['routing_id'] = routing.id
            
            bom = self.env['mrp.bom'].create(bom_vals)
            return bom
            
        except Exception as e:
            _logger.error('Error creating BOM for %s: %s', product.name, str(e))
            return None
    
    def action_download_template(self):
        """Download Excel template"""
        # This would generate and download a template Excel file
        # For now, just show instructions
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Template Info'),
                'message': _('Please create Excel file with sheets: Components, BOM Materials, BOM Operations'),
                'type': 'info',
                'sticky': False,
            }
        }
