# -*- coding: utf-8 -*-

from odoo import models, fields, api, tools, _
from odoo.exceptions import UserError, ValidationError
import logging

_logger = logging.getLogger(__name__)


class WorkOrderExecution(models.Model):
    _name = 'work.order.execution'
    _description = 'Work Order Execution'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc'

    name = fields.Char(
        string='Execution Reference',
        required=True,
        copy=False,
        readonly=True,
        default=lambda self: _('New'),
        tracking=True
    )
    project_id = fields.Many2one(
        'project.definition',
        string='Project',
        required=True,
        tracking=True
    )
    product_id = fields.Many2one(
        'product.product',
        string='Product',
        required=True,
        tracking=True
    )
    state = fields.Selection([
        ('draft', 'Draft'),
        ('loaded', 'Work Orders Loaded'),
        ('in_progress', 'In Progress'),
        ('done', 'Done'),
        ('cancelled', 'Cancelled'),
    ], string='Status', default='draft', tracking=True)

    work_order_line_ids = fields.One2many(
        'work.order.execution.line',
        'execution_id',
        string='Work Order Lines'
    )

    company_id = fields.Many2one(
        'res.company',
        string='Company',
        default=lambda self: self.env.company
    )

    notes = fields.Text(string='Notes')

    total_components = fields.Integer(
        string='Total Components',
        compute='_compute_totals',
        store=True
    )
    completed_components = fields.Integer(
        string='Completed Components',
        compute='_compute_totals',
        store=True
    )
    in_progress_components = fields.Integer(
        string='In Progress',
        compute='_compute_totals',
        store=True
    )

    # Smart button counts
    material_issue_count = fields.Integer(
        string='Material Issues',
        compute='_compute_material_issue_count'
    )
    operation_actual_count = fields.Integer(
        string='Operations Actual',
        compute='_compute_operation_actual_count'
    )

    @api.model
    def create(self, vals):
        if vals.get('name', _('New')) == _('New'):
            vals['name'] = self.env['ir.sequence'].next_by_code('work.order.execution') or _('New')
        return super(WorkOrderExecution, self).create(vals)

    @api.depends('work_order_line_ids.production_state')
    def _compute_totals(self):
        for record in self:
            record.total_components = len(record.work_order_line_ids)
            record.completed_components = len(record.work_order_line_ids.filtered(
                lambda l: l.production_state == 'done'
            ))
            record.in_progress_components = len(record.work_order_line_ids.filtered(
                lambda l: l.production_state in ('confirmed', 'progress', 'to_close')
            ))

    def _compute_material_issue_count(self):
        """Count material moves (issues) for selected work orders"""
        for record in self:
            selected_lines = record.work_order_line_ids.filtered(lambda l: l.selected)
            if selected_lines:
                production_ids = selected_lines.mapped('production_id').ids

                # Count stock moves that are material consumption
                # Try multiple approaches to find moves
                moves = self.env['stock.move'].search([
                    '|',
                    ('raw_material_production_id', 'in', production_ids),
                    '&',
                    ('production_id', 'in', production_ids),
                    ('location_dest_id.usage', '=', 'production')
                ])

                # If no moves found, try from move lines
                if not moves:
                    move_lines = self.env['stock.move.line'].search([
                        ('production_id', 'in', production_ids),
                        ('location_dest_id.usage', '=', 'production')
                    ])
                    moves = move_lines.mapped('move_id')

                record.material_issue_count = len(moves)
            else:
                record.material_issue_count = 0

    def _compute_operation_actual_count(self):
        """Count workorders for selected work orders"""
        for record in self:
            selected_lines = record.work_order_line_ids.filtered(lambda l: l.selected)
            if selected_lines:
                production_ids = selected_lines.mapped('production_id').ids
                # Count all workorders for selected productions
                workorders = self.env['mrp.workorder'].search([
                    ('production_id', 'in', production_ids),
                ])
                record.operation_actual_count = len(workorders)
            else:
                record.operation_actual_count = 0

    @api.onchange('project_id')
    def _onchange_project_id(self):
        self.product_id = False
        if self.project_id:
            product_ids = self.project_id.product_line_ids.mapped('product_id').ids
            return {'domain': {'product_id': [('id', 'in', product_ids)]}}
        return {'domain': {'product_id': []}}

    def action_load_work_orders(self):
        self.ensure_one()

        if not self.product_id or not self.project_id:
            raise UserError(_('Please select Project and Product first!'))

        # Clear existing lines
        self.work_order_line_ids.unlink()

        # Find material planning for this project and product
        planning = self.env['material.production.planning'].search([
            ('project_id', '=', self.project_id.id),
            ('product_id', '=', self.product_id.id),
            ('state', 'in', ['work_orders_created', 'done'])
        ], limit=1, order='create_date desc')

        if not planning:
            # Check if there's a planning in earlier state
            draft_planning = self.env['material.production.planning'].search([
                ('project_id', '=', self.project_id.id),
                ('product_id', '=', self.product_id.id),
            ], limit=1, order='create_date desc')

            if draft_planning:
                raise UserError(_(
                    'Material Planning exists but no work orders created yet!\n\n'
                    'Planning: %s\n'
                    'State: %s\n\n'
                    'Please go to Material Planning and create work orders first:\n'
                    'Material Planning → %s → Create Work Orders'
                ) % (draft_planning.name, dict(draft_planning._fields['state'].selection).get(draft_planning.state),
                     draft_planning.name))
            else:
                raise UserError(_(
                    'No Material Planning found for this project and product!\n\n'
                    'Project: %s\n'
                    'Product: %s\n\n'
                    'Please create a Material Planning first:\n'
                    'Material Planning → Create → Select Project & Product → Load Components → Create Work Orders'
                ) % (self.project_id.name, self.product_id.name))

        if not planning.production_order_ids:
            raise UserError(_(
                'Material Planning exists but no production orders found!\n\n'
                'Planning: %s\n\n'
                'Please create work orders from Material Planning:\n'
                'Material Planning → %s → Create Work Orders'
            ) % (planning.name, planning.name))

        # Get all production orders from planning
        productions = planning.production_order_ids

        # Create lines for each production order
        line_vals = []
        total_operations = 0
        for production in productions:
            # Confirm production if in draft state
            if production.state == 'draft':
                production.action_confirm()

            # Create workorders if they don't exist
            if not production.workorder_ids and production.state in ('confirmed', 'progress'):
                try:
                    production._create_workorder()
                    _logger.info('Created workorders for production %s', production.name)
                except Exception as e:
                    _logger.warning('Could not create workorders for %s: %s', production.name, str(e))

            # Create execution line
            line = self.env['work.order.execution.line'].create({
                'execution_id': self.id,
                'component_id': production.product_id.id,
                'quantity': production.product_qty,
                'weight': production.product_id.weight * production.product_qty,
                'production_id': production.id,
            })

            # Create operation lines for each workorder
            ops_created = self._load_operations_for_line(line)
            total_operations += ops_created

        self.state = 'loaded'

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Success'),
                'message': _('%s work orders loaded with %s operations!') % (len(productions), total_operations),
                'type': 'success',
                'sticky': False,
            }
        }

    def _load_operations_for_line(self, execution_line):
        """Load operations for a production order into operation lines"""
        if not execution_line.production_id.workorder_ids:
            _logger.warning('No workorders found for production %s', execution_line.production_id.name)
            return 0

        operation_vals = []
        sequence = 10
        for workorder in execution_line.production_id.workorder_ids.sorted(lambda w: w.id):
            # Get operation name
            op_name = workorder.name
            if not op_name and workorder.operation_id:
                op_name = workorder.operation_id.name
            if not op_name:
                op_name = 'Operation %s' % workorder.id

            operation_vals.append({
                'execution_line_id': execution_line.id,
                'workorder_id': workorder.id,
                'name': op_name,
                'workcenter_id': workorder.workcenter_id.id if workorder.workcenter_id else False,
                'duration_expected': workorder.duration_expected or 0.0,
                'sequence': sequence,
            })
            sequence += 10

        # Create operation lines
        if operation_vals:
            self.env['work.order.operation.line'].create(operation_vals)
            _logger.info('Created %d operation lines for %s', len(operation_vals), execution_line.component_id.name)
            return len(operation_vals)

        return 0

    def action_start_selected(self):
        """Start selected work orders and auto-issue available materials"""
        selected_lines = self.work_order_line_ids.filtered(lambda l: l.selected)

        if not selected_lines:
            raise UserError(_('Please select at least one work order to start!'))

        total_issued = 0
        total_moves = 0
        messages = []

        for line in selected_lines:
            # Start the production
            line.action_start_production()

            # Auto-issue available materials
            issued, total = self._auto_issue_materials(line.production_id)
            total_issued += issued
            total_moves += total

            if issued > 0:
                messages.append(_('Production %s: %s/%s materials issued') %
                                (line.production_id.name, issued, total))

        self.state = 'in_progress'

        # Prepare notification message
        if total_issued > 0:
            message = _('%s work orders started!\n%s/%s materials auto-issued.\n\n') % (
                len(selected_lines), total_issued, total_moves
            )
            message += '\n'.join(messages)
            notification_type = 'success'
        else:
            message = _('%s work orders started!\nNo materials available to issue automatically.') % len(selected_lines)
            notification_type = 'warning'

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _('Work Orders Started'),
                'message': message,
                'type': notification_type,
                'sticky': True,
            }
        }

    def action_issue_materials_for_selected(self):
        """Manually issue available materials for selected work orders"""
        self.ensure_one()

        selected_lines = self.work_order_line_ids.filtered(lambda l: l.selected)

        if not selected_lines:
            raise UserError(_('Please select at least one work order first!'))

        total_issued = 0
        total_moves = 0
        messages = []
        stock_issues = []

        for line in selected_lines:
            production = line.production_id

            # Skip if production not confirmed
            if production.state not in ('confirmed', 'progress', 'to_close'):
                if production.state == 'draft':
                    # Try to confirm it
                    try:
                        production.action_confirm()
                        messages.append(_('ℹ️ Production %s: Confirmed automatically') % production.name)
                    except Exception as e:
                        messages.append(_('⚠️ Production %s: Cannot confirm - %s') % (production.name, str(e)))
                        continue
                else:
                    messages.append(_('⚠️ Production %s: Not in correct state (%s)') %
                                    (production.name, production.state))
                    continue

            # Check material availability before issuing
            raw_moves = production.move_raw_ids.filtered(lambda m: m.state not in ('done', 'cancel'))

            if not raw_moves:
                messages.append(_('ℹ️ Production %s: No materials to issue') % production.name)
                continue

            # Analyze what's missing
            missing_materials = []
            for move in raw_moves:
                if move.product_id.qty_available < move.product_uom_qty:
                    missing_materials.append({
                        'product': move.product_id.name,
                        'required': move.product_uom_qty,
                        'available': move.product_id.qty_available,
                        'missing': move.product_uom_qty - move.product_id.qty_available
                    })

            # Try to reserve all materials first
            try:
                production.action_assign()
            except Exception as e:
                _logger.warning('Could not assign production %s: %s', production.name, str(e))

            # Auto-issue materials
            issued, total = self._auto_issue_materials(production)
            total_issued += issued
            total_moves += total

            if issued > 0:
                messages.append(_('✅ Production %s: %s/%s materials issued') %
                                (production.name, issued, total))
            elif total > 0:
                messages.append(_('⚠️ Production %s: 0/%s materials issued') %
                                (production.name, total))

                # Add stock issue details
                if missing_materials:
                    stock_msg = _('   Missing materials:')
                    for mat in missing_materials:
                        stock_msg += _('\n   • %s: Need %.2f, Have %.2f (Missing: %.2f)') % (
                            mat['product'], mat['required'], mat['available'], mat['missing']
                        )
                    stock_issues.append(stock_msg)
            else:
                messages.append(_('ℹ️ Production %s: No materials to issue') % production.name)

        # Prepare notification
        if total_issued > 0:
            title = _('Materials Issued Successfully')
            message = _('✅ Issued %s out of %s materials.\n\n') % (total_issued, total_moves)
            message += '\n'.join(messages)
            if stock_issues:
                message += _('\n\n📋 Stock Issues:\n') + '\n'.join(stock_issues)
            notification_type = 'success'
        elif total_moves > 0:
            title = _('No Materials Available to Issue')
            message = _('⚠️ Could not issue materials. Check stock levels and reservations.\n\n')
            message += '\n'.join(messages)
            if stock_issues:
                message += _('\n\n📋 Stock Issues:\n') + '\n'.join(stock_issues)
                message += _('\n\n💡 Tip: Receive materials via Purchase Orders or adjust stock levels.')
            notification_type = 'warning'
        else:
            title = _('No Materials to Issue')
            message = _('ℹ️ Selected work orders have no pending materials.\n\n')
            message += '\n'.join(messages)
            notification_type = 'info'

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': title,
                'message': message,
                'type': notification_type,
                'sticky': True,
            }
        }

    def action_open_process_wizard(self):
        """Open the process all wizard"""
        self.ensure_one()

        selected_lines = self.work_order_line_ids.filtered(lambda l: l.selected)
        if not selected_lines:
            raise UserError(_('Please select at least one work order first!'))

        return {
            'type': 'ir.actions.act_window',
            'name': _('Process Work Orders'),
            'res_model': 'work.order.process.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_execution_id': self.id,
            }
        }

    def _auto_issue_materials(self, production):
        """Automatically issue available materials for a production order"""
        issued_count = 0
        total_count = 0

        # First, ensure production is confirmed
        if production.state == 'draft':
            try:
                production.action_confirm()
            except Exception as e:
                _logger.warning('Could not confirm production %s: %s', production.name, str(e))
                return 0, 0

        # Check availability and reserve materials
        if production.state in ('confirmed', 'progress', 'to_close'):
            try:
                production.action_assign()
            except Exception as e:
                _logger.warning('Could not check availability for production %s: %s', production.name, str(e))

        # Get all raw material moves for this production
        raw_moves = production.move_raw_ids.filtered(
            lambda m: m.state not in ('done', 'cancel')
        )

        total_count = len(raw_moves)

        if total_count == 0:
            _logger.info('No pending materials for production %s', production.name)
            return 0, 0

        for move in raw_moves:
            try:
                # Skip if already done or cancelled
                if move.state in ('done', 'cancel'):
                    continue

                product = move.product_id
                required_qty = move.product_uom_qty
                available_qty = product.qty_available

                _logger.info('Material %s: Required=%s, Available=%s, State=%s',
                             product.name, required_qty, available_qty, move.state)

                # Try to reserve if not already reserved
                if move.state != 'assigned':
                    try:
                        move._action_assign()
                        _logger.info('Reserved material %s for production %s', product.name, production.name)
                    except Exception as e:
                        _logger.warning('Could not reserve %s: %s', product.name, str(e))

                # Now try to issue the material
                if move.state == 'assigned':
                    # Material is reserved, set quantities and validate
                    try:
                        # Set quantity done on move lines - ODOO 17 FIX
                        if move.move_line_ids:
                            for move_line in move.move_line_ids:
                                # Check which field to use (Odoo 17 uses 'quantity')
                                if hasattr(move_line, 'quantity'):
                                    if move_line.quantity > 0:
                                        continue  # Already set
                                    # Get reserved quantity
                                    if hasattr(move_line, 'quantity'):
                                        reserved = move_line.quantity
                                    elif hasattr(move_line, 'reserved_uom_qty'):
                                        reserved = move_line.reserved_uom_qty
                                    else:
                                        reserved = move_line.reserved_qty
                                    move_line.quantity = reserved
                                else:
                                    # Older Odoo versions
                                    if move_line.qty_done > 0:
                                        continue
                                    move_line.qty_done = move_line.reserved_qty
                        else:
                            # No move lines - try to create them
                            move._action_assign()
                            for move_line in move.move_line_ids:
                                if hasattr(move_line, 'quantity'):
                                    reserved = move_line.quantity if hasattr(move_line,
                                                                             'quantity') else move_line.reserved_qty
                                    move_line.quantity = reserved
                                else:
                                    move_line.qty_done = move_line.reserved_qty

                        # Validate the move if quantity is set
                        if move.move_line_ids:
                            # Check total quantity - ODOO 17 FIX
                            if hasattr(move.move_line_ids[0], 'quantity'):
                                total_qty = sum(move.move_line_ids.mapped('quantity'))
                            else:
                                total_qty = sum(move.move_line_ids.mapped('qty_done'))

                            if total_qty > 0:
                                move._action_done()
                                issued_count += 1
                                _logger.info('✅ Auto-issued material: %s (%.2f) for production %s',
                                             product.name, total_qty, production.name)
                    except Exception as e:
                        _logger.warning('Could not validate move for %s: %s', product.name, str(e))

                elif available_qty >= required_qty:
                    # Material is available but not reserved - force issue
                    try:
                        # Force reserve
                        move._action_assign()

                        if move.state == 'assigned' and move.move_line_ids:
                            for move_line in move.move_line_ids:
                                if hasattr(move_line, 'quantity'):
                                    reserved = move_line.quantity if hasattr(move_line,
                                                                             'quantity') else move_line.reserved_qty
                                    move_line.quantity = reserved
                                else:
                                    move_line.qty_done = move_line.reserved_qty

                            move._action_done()
                            issued_count += 1
                            _logger.info('✅ Force-issued material: %s for production %s',
                                         product.name, production.name)
                    except Exception as e:
                        _logger.warning('Could not force-issue %s: %s', product.name, str(e))

                else:
                    # Not enough stock
                    _logger.info('⚠️  Material %s: Available=%.2f, Required=%.2f (insufficient)',
                                 product.name, available_qty, required_qty)

            except Exception as e:
                _logger.error('Error processing material %s for production %s: %s',
                              move.product_id.name if move.product_id else 'Unknown',
                              production.name, str(e))
                continue

        return issued_count, total_count

    def action_done(self):
        self.write({'state': 'done'})

    def action_cancel(self):
        self.write({'state': 'cancelled'})

    def action_export_operations_excel(self):
        """Export operations tracking to Excel"""
        self.ensure_one()

        # Check if we have any operations to export
        if not self.work_order_line_ids:
            raise UserError(_('No work orders loaded yet! Please load work orders first.'))

        # Collect all operation lines
        all_operations = self.env['work.order.operation.line'].search([
            ('execution_id', '=', self.id)
        ])

        if not all_operations:
            raise UserError(_('No operations found! Make sure production orders have workorders.'))

        # Prepare data with weight information
        operations_data = []
        for op_line in all_operations:
            # Get component weight
            component = op_line.component_id
            unit_weight = component.weight if component else 0
            quantity = op_line.execution_line_id.quantity if op_line.execution_line_id else 0
            qty_to_produce = op_line.qty_production or 0
            qty_produced = op_line.qty_produced or 0

            operations_data.append({
                'production_order': op_line.production_id.name if op_line.production_id else '',
                'component': component.display_name if component else '',
                'unit_weight': unit_weight,
                'quantity': quantity,
                'total_weight': quantity * unit_weight,
                'operation': op_line.name or '',
                'workcenter': op_line.workcenter_id.name if op_line.workcenter_id else '',
                'state': dict(self.env['mrp.workorder']._fields['state'].selection).get(op_line.state,
                                                                                        op_line.state or 'pending'),
                'qty_to_produce': qty_to_produce,
                'weight_to_produce': qty_to_produce * unit_weight,
                'qty_produced': qty_produced,
                'weight_produced': qty_produced * unit_weight,
                'progress': op_line.progress_percentage or 0,
                'expected_duration': op_line.duration_expected or 0,
                'real_duration': op_line.duration_real or 0,
                'start_date': op_line.date_start.strftime('%Y-%m-%d %H:%M') if op_line.date_start else '',
                'finish_date': op_line.date_finished.strftime('%Y-%m-%d %H:%M') if op_line.date_finished else '',
            })

        if not operations_data:
            raise UserError(_('No operation data to export!'))

        # Create workbook
        try:
            import xlsxwriter
            import io
            import base64

            output = io.BytesIO()
            workbook = xlsxwriter.Workbook(output, {'in_memory': True})
            worksheet = workbook.add_worksheet('Operations Tracking')

            # Formats
            header_format = workbook.add_format({
                'bold': True,
                'bg_color': '#4CAF50',
                'font_color': 'white',
                'border': 1,
                'align': 'center',
                'valign': 'vcenter'
            })

            cell_format = workbook.add_format({
                'border': 1,
                'align': 'left',
                'valign': 'vcenter'
            })

            number_format = workbook.add_format({
                'border': 1,
                'align': 'right',
                'num_format': '0.00'
            })

            percent_format = workbook.add_format({
                'border': 1,
                'align': 'right',
                'num_format': '0.00"%"'
            })

            # Status colors
            status_formats = {
                'Done': workbook.add_format({'border': 1, 'bg_color': '#C8E6C9', 'align': 'center'}),
                'In Progress': workbook.add_format({'border': 1, 'bg_color': '#FFF9C4', 'align': 'center'}),
                'Progress': workbook.add_format({'border': 1, 'bg_color': '#FFF9C4', 'align': 'center'}),
                'Ready': workbook.add_format({'border': 1, 'bg_color': '#B3E5FC', 'align': 'center'}),
                'Pending': workbook.add_format({'border': 1, 'bg_color': '#F5F5F5', 'align': 'center'}),
                'Waiting': workbook.add_format({'border': 1, 'bg_color': '#F5F5F5', 'align': 'center'}),
                'Cancelled': workbook.add_format({'border': 1, 'bg_color': '#FFCDD2', 'align': 'center'}),
                'Cancel': workbook.add_format({'border': 1, 'bg_color': '#FFCDD2', 'align': 'center'}),
            }

            # Headers with weight columns
            headers = [
                'Production Order', 'Component', 'Unit Weight (kg)',
                'Quantity', 'Total Weight (kg)',
                'Operation', 'Work Center', 'State',
                'Qty to Produce', 'Weight to Produce (kg)',
                'Qty Produced', 'Weight Produced (kg)',
                'Progress %',
                'Expected Duration (min)', 'Real Duration (min)',
                'Start Date', 'Finish Date'
            ]

            for col, header in enumerate(headers):
                worksheet.write(0, col, header, header_format)

            # Data with weight columns
            row = 1
            for data in operations_data:
                col = 0
                worksheet.write(row, col, data['production_order'], cell_format);
                col += 1
                worksheet.write(row, col, data['component'], cell_format);
                col += 1
                worksheet.write(row, col, data['unit_weight'], number_format);
                col += 1
                worksheet.write(row, col, data['quantity'], number_format);
                col += 1
                worksheet.write(row, col, data['total_weight'], number_format);
                col += 1
                worksheet.write(row, col, data['operation'], cell_format);
                col += 1
                worksheet.write(row, col, data['workcenter'], cell_format);
                col += 1

                # Status with color
                status = data['state']
                status_fmt = status_formats.get(status, cell_format)
                worksheet.write(row, col, status, status_fmt);
                col += 1

                worksheet.write(row, col, data['qty_to_produce'], number_format);
                col += 1
                worksheet.write(row, col, data['weight_to_produce'], number_format);
                col += 1
                worksheet.write(row, col, data['qty_produced'], number_format);
                col += 1
                worksheet.write(row, col, data['weight_produced'], number_format);
                col += 1
                worksheet.write(row, col, data['progress'], percent_format);
                col += 1
                worksheet.write(row, col, data['expected_duration'], number_format);
                col += 1
                worksheet.write(row, col, data['real_duration'], number_format);
                col += 1
                worksheet.write(row, col, data['start_date'], cell_format);
                col += 1
                worksheet.write(row, col, data['finish_date'], cell_format);
                col += 1

                row += 1

            # Column widths with weight columns
            worksheet.set_column('A:A', 20)  # Production Order
            worksheet.set_column('B:B', 25)  # Component
            worksheet.set_column('C:C', 15)  # Unit Weight
            worksheet.set_column('D:D', 12)  # Quantity
            worksheet.set_column('E:E', 16)  # Total Weight
            worksheet.set_column('F:F', 20)  # Operation
            worksheet.set_column('G:G', 15)  # Work Center
            worksheet.set_column('H:H', 15)  # State
            worksheet.set_column('I:I', 14)  # Qty to Produce
            worksheet.set_column('J:J', 18)  # Weight to Produce
            worksheet.set_column('K:K', 14)  # Qty Produced
            worksheet.set_column('L:L', 18)  # Weight Produced
            worksheet.set_column('M:M', 12)  # Progress
            worksheet.set_column('N:O', 18)  # Durations
            worksheet.set_column('P:Q', 18)  # Dates

            # Add summary section
            row += 2
            summary_header_format = workbook.add_format({
                'bold': True,
                'bg_color': '#4CAF50',
                'font_color': 'white',
                'border': 1,
                'align': 'left'
            })

            worksheet.write(row, 0, 'SUMMARY', summary_header_format)
            row += 1

            # Calculate totals
            total_quantity = sum(d['quantity'] for d in operations_data)
            total_weight = sum(d['total_weight'] for d in operations_data)
            total_to_produce = sum(d['qty_to_produce'] for d in operations_data)
            total_weight_to_produce = sum(d['weight_to_produce'] for d in operations_data)
            total_produced = sum(d['qty_produced'] for d in operations_data)
            total_weight_produced = sum(d['weight_produced'] for d in operations_data)
            total_expected_duration = sum(d['expected_duration'] for d in operations_data)
            total_real_duration = sum(d['real_duration'] for d in operations_data)

            # Count operations by status
            status_counts = {}
            for data in operations_data:
                status = data['state']
                status_counts[status] = status_counts.get(status, 0) + 1

            summary_data = [
                ('Total Operations:', len(operations_data), ''),
                ('', '', ''),  # Empty row
                ('Total Component Quantity:', total_quantity, ''),
                ('Total Component Weight:', total_weight, 'kg'),
                ('', '', ''),  # Empty row
                ('Total Qty to Produce:', total_to_produce, ''),
                ('Total Weight to Produce:', total_weight_to_produce, 'kg'),
                ('', '', ''),  # Empty row
                ('Total Qty Produced:', total_produced, ''),
                ('Total Weight Produced:', total_weight_produced, 'kg'),
                ('', '', ''),  # Empty row
                ('Total Expected Duration:', total_expected_duration, 'min'),
                ('Total Real Duration:', total_real_duration, 'min'),
                ('', '', ''),  # Empty row
            ]

            # Add status counts
            summary_data.append(('Operations by Status:', '', ''))
            for status, count in sorted(status_counts.items()):
                summary_data.append((f'  {status}:', count, ''))

            for label, value, unit in summary_data:
                worksheet.write(row, 0, label, cell_format)
                if value != '':
                    worksheet.write(row, 1, value, number_format)
                if unit:
                    worksheet.write(row, 2, unit, cell_format)
                row += 1

            # Freeze first row
            worksheet.freeze_panes(1, 0)

            workbook.close()
            output.seek(0)

            # Create attachment
            file_data = base64.b64encode(output.read())
            filename = 'Operations_Tracking_%s.xlsx' % self.name.replace('/', '_')

            attachment = self.env['ir.attachment'].create({
                'name': filename,
                'datas': file_data,
                'res_model': self._name,
                'res_id': self.id,
                'type': 'binary',
            })

            return {
                'type': 'ir.actions.act_url',
                'url': '/web/content/%s?download=true' % attachment.id,
                'target': 'new',
            }

        except ImportError:
            raise UserError(_('Please install xlsxwriter library: pip install xlsxwriter'))
        except Exception as e:
            raise UserError(_('Error creating Excel file: %s') % str(e))

    def action_export_material_planning_excel(self):
        """Export material planning with detailed tracking - FIXED FOR SHORTAGE"""
        self.ensure_one()

        if not self.work_order_line_ids:
            raise UserError(_('No work orders loaded yet! Please load work orders first.'))

        # Collect all materials from all production orders
        materials_data = []

        for line in self.work_order_line_ids:
            production = line.production_id
            if not production:
                continue

            # Get BOM for this production
            bom = production.bom_id
            if not bom:
                # If no BOM, treat the product itself as material
                materials_data.append(self._get_material_data(
                    line.component_id,
                    line.component_id,
                    line.quantity,
                    production
                ))
                continue

            # Get materials from BOM
            for bom_line in bom.bom_line_ids:
                material = bom_line.product_id
                required_qty = bom_line.product_qty * production.product_qty

                materials_data.append(self._get_material_data(
                    line.component_id,
                    material,
                    required_qty,
                    production
                ))

        if not materials_data:
            raise UserError(_('No material data found for export!'))

        # Create Excel file
        try:
            import xlsxwriter
            import io
            import base64

            output = io.BytesIO()
            workbook = xlsxwriter.Workbook(output, {'in_memory': True})
            worksheet = workbook.add_worksheet('Material Planning')

            # Formats
            header_format = workbook.add_format({
                'bold': True,
                'bg_color': '#2E86C1',
                'font_color': 'white',
                'border': 1,
                'align': 'center',
                'valign': 'vcenter',
                'text_wrap': True
            })

            cell_format = workbook.add_format({
                'border': 1,
                'align': 'left',
                'valign': 'vcenter'
            })

            number_format = workbook.add_format({
                'border': 1,
                'align': 'right',
                'num_format': '0.00'
            })

            currency_format = workbook.add_format({
                'border': 1,
                'align': 'right',
                'num_format': '#,##0.00'
            })

            # Status colors
            status_colors = {
                'sufficient': workbook.add_format({'border': 1, 'bg_color': '#D5F4E6', 'align': 'center'}),
                'partial': workbook.add_format({'border': 1, 'bg_color': '#FCF3CF', 'align': 'center'}),
                'shortage': workbook.add_format({'border': 1, 'bg_color': '#F9EBEA', 'align': 'center'}),
                'ordered': workbook.add_format({'border': 1, 'bg_color': '#D6EAF8', 'align': 'center'}),
            }

            # Headers with both Qty and Weight columns
            headers = [
                'Production Order', 'Component', 'Material', 'UoM', 'Unit Weight (kg)',
                'Required Qty', 'Required Weight (kg)',
                'Available Qty', 'Available Weight (kg)',
                'Reserved Qty', 'Reserved Weight (kg)',
                'Free Qty', 'Free Weight (kg)',
                'Shortage Qty', 'Shortage Weight (kg)',
                'In RFQ Qty', 'In RFQ Weight (kg)',
                'In PO Qty', 'In PO Weight (kg)',
                'Received Qty', 'Received Weight (kg)',
                'Issued Qty', 'Issued Weight (kg)',
                'Status', 'Standard Cost', 'Total Cost'
            ]

            for col, header in enumerate(headers):
                worksheet.write(0, col, header, header_format)

            # Data rows with both quantities and weights
            row = 1
            for data in materials_data:
                col = 0
                # Get material weight
                material_weight = data.get('unit_weight', 0)

                # Basic info
                worksheet.write(row, col, data['production_order'], cell_format);
                col += 1
                worksheet.write(row, col, data['component'], cell_format);
                col += 1
                worksheet.write(row, col, data['material'], cell_format);
                col += 1
                worksheet.write(row, col, data['uom'], cell_format);
                col += 1
                worksheet.write(row, col, material_weight, number_format);
                col += 1

                # Required Qty & Weight
                worksheet.write(row, col, data['required_qty'], number_format);
                col += 1
                worksheet.write(row, col, data['required_qty'] * material_weight, number_format);
                col += 1

                # Available Qty & Weight
                worksheet.write(row, col, data['available_stock'], number_format);
                col += 1
                worksheet.write(row, col, data['available_stock'] * material_weight, number_format);
                col += 1

                # Reserved Qty & Weight
                worksheet.write(row, col, data['reserved_qty'], number_format);
                col += 1
                worksheet.write(row, col, data['reserved_qty'] * material_weight, number_format);
                col += 1

                # Free Qty & Weight
                worksheet.write(row, col, data['free_stock'], number_format);
                col += 1
                worksheet.write(row, col, data['free_stock'] * material_weight, number_format);
                col += 1

                # Shortage Qty & Weight - NOW CORRECTLY CALCULATED!
                worksheet.write(row, col, data['shortage_qty'], number_format);
                col += 1
                worksheet.write(row, col, data['shortage_qty'] * material_weight, number_format);
                col += 1

                # In RFQ Qty & Weight
                worksheet.write(row, col, data['in_rfq_qty'], number_format);
                col += 1
                worksheet.write(row, col, data['in_rfq_qty'] * material_weight, number_format);
                col += 1

                # In PO Qty & Weight
                worksheet.write(row, col, data['in_po_qty'], number_format);
                col += 1
                worksheet.write(row, col, data['in_po_qty'] * material_weight, number_format);
                col += 1

                # Received Qty & Weight
                worksheet.write(row, col, data['received_qty'], number_format);
                col += 1
                worksheet.write(row, col, data['received_qty'] * material_weight, number_format);
                col += 1

                # Issued Qty & Weight
                worksheet.write(row, col, data['issued_qty'], number_format);
                col += 1
                worksheet.write(row, col, data['issued_qty'] * material_weight, number_format);
                col += 1

                # Status with color
                status = data['status']
                status_fmt = status_colors.get(status, cell_format)
                worksheet.write(row, col, status.title(), status_fmt);
                col += 1

                # Costs
                worksheet.write(row, col, data['standard_cost'], currency_format);
                col += 1
                worksheet.write(row, col, data['total_cost'], currency_format);
                col += 1

                row += 1

            # Add summary section with weight totals
            row += 2
            summary_header_format = workbook.add_format({
                'bold': True,
                'bg_color': '#5DADE2',
                'font_color': 'white',
                'border': 1,
                'align': 'left'
            })

            worksheet.write(row, 0, 'SUMMARY', summary_header_format)
            row += 1

            # Calculate totals (quantities)
            total_required = sum(d['required_qty'] for d in materials_data)
            total_available = sum(d['available_stock'] for d in materials_data)
            total_shortage = sum(d['shortage_qty'] for d in materials_data)
            total_in_rfq = sum(d['in_rfq_qty'] for d in materials_data)
            total_in_po = sum(d['in_po_qty'] for d in materials_data)
            total_received = sum(d['received_qty'] for d in materials_data)
            total_issued = sum(d['issued_qty'] for d in materials_data)
            total_cost = sum(d['total_cost'] for d in materials_data)

            # Calculate totals (weights)
            total_required_weight = sum(d['required_qty'] * d.get('unit_weight', 0) for d in materials_data)
            total_available_weight = sum(d['available_stock'] * d.get('unit_weight', 0) for d in materials_data)
            total_shortage_weight = sum(d['shortage_qty'] * d.get('unit_weight', 0) for d in materials_data)
            total_in_rfq_weight = sum(d['in_rfq_qty'] * d.get('unit_weight', 0) for d in materials_data)
            total_in_po_weight = sum(d['in_po_qty'] * d.get('unit_weight', 0) for d in materials_data)
            total_received_weight = sum(d['received_qty'] * d.get('unit_weight', 0) for d in materials_data)
            total_issued_weight = sum(d['issued_qty'] * d.get('unit_weight', 0) for d in materials_data)

            summary_data = [
                ('Total Required:', total_required, total_required_weight),
                ('Total Available:', total_available, total_available_weight),
                ('Total Shortage:', total_shortage, total_shortage_weight),
                ('Total in RFQ:', total_in_rfq, total_in_rfq_weight),
                ('Total in PO:', total_in_po, total_in_po_weight),
                ('Total Received:', total_received, total_received_weight),
                ('Total Issued:', total_issued, total_issued_weight),
                ('', '', ''),  # Empty row
                ('Total Estimated Cost:', total_cost, ''),
            ]

            for label, qty_value, weight_value in summary_data:
                worksheet.write(row, 0, label, cell_format)
                if label == 'Total Estimated Cost:':
                    worksheet.merge_range(row, 1, row, 2, qty_value, currency_format)
                elif label:  # Not empty row
                    worksheet.write(row, 1, qty_value, number_format)
                    worksheet.write(row, 2, weight_value, number_format)
                row += 1

            # Column widths
            worksheet.set_column('A:A', 20)  # Production Order
            worksheet.set_column('B:B', 25)  # Component
            worksheet.set_column('C:C', 30)  # Material
            worksheet.set_column('D:D', 10)  # UoM
            worksheet.set_column('E:E', 15)  # Unit Weight
            worksheet.set_column('F:W', 14)  # All Qty and Weight columns
            worksheet.set_column('X:X', 12)  # Status
            worksheet.set_column('Y:Z', 14)  # Costs

            # Freeze first row
            worksheet.freeze_panes(1, 0)

            workbook.close()
            output.seek(0)

            # Create attachment
            file_data = base64.b64encode(output.read())
            filename = 'Material_Planning_%s.xlsx' % self.name.replace('/', '_')

            attachment = self.env['ir.attachment'].create({
                'name': filename,
                'datas': file_data,
                'res_model': self._name,
                'res_id': self.id,
                'type': 'binary',
            })

            return {
                'type': 'ir.actions.act_url',
                'url': '/web/content/%s?download=true' % attachment.id,
                'target': 'new',
            }

        except ImportError:
            raise UserError(_('Please install xlsxwriter library: pip install xlsxwriter'))
        except Exception as e:
            raise UserError(_('Error creating Excel file: %s') % str(e))

    def _get_material_data(self, component, material, required_qty, production):
        """Get detailed material data for Excel export - FIXED: No repeated PO/RFQ quantities"""

        # Get stock information
        available_stock = material.qty_available
        reserved_qty = material.outgoing_qty
        free_stock = available_stock - reserved_qty

        # Find the planning record for this execution
        planning = self.env['material.production.planning'].search([
            ('project_id', '=', self.project_id.id),
            ('product_id', '=', self.product_id.id),
        ], limit=1, order='create_date desc')

        # Get linked RFQ/PO IDs from planning
        linked_po_ids = planning.rfq_ids.ids if planning else []

        # ============================================================
        # Calculate issued quantity
        # ============================================================
        issued_moves = self.env['stock.move'].search([
            '|',
            '&',
            ('raw_material_production_id', '=', production.id),
            ('product_id', '=', material.id),
            '&',
            ('production_id', '=', production.id),
            ('product_id', '=', material.id),
            ('state', '=', 'done')
        ])
        issued_qty = sum(issued_moves.mapped('product_uom_qty'))

        # If no moves found via production link, try from location
        if issued_qty == 0:
            issued_moves_alt = self.env['stock.move'].search([
                ('product_id', '=', material.id),
                ('reference', 'ilike', production.name),
                ('location_dest_id.usage', '=', 'production'),
                ('state', '=', 'done')
            ])
            issued_qty = sum(issued_moves_alt.mapped('product_uom_qty'))

        # ============================================================
        # Calculate shortage considering issued materials
        # ============================================================
        remaining_required = max(0, required_qty - issued_qty)
        shortage_qty = max(0, remaining_required - free_stock)

        # ============================================================
        # FIX: Search for RFQ/PO ONLY for THIS specific production
        # This prevents counting the same PO line multiple times
        # ============================================================

        # Search for RFQs (draft/sent) - Match THIS production specifically
        rfq_domain = [
            ('product_id', '=', material.id),
            ('order_id.state', 'in', ['draft', 'sent', 'to approve']),
            '|',
            ('order_id.origin', '=', production.name),  # EXACT match
            '&',
            ('order_id.id', 'in', linked_po_ids),
            ('order_id.origin', 'ilike', production.name)
        ]

        # Get unique RFQ lines (avoid duplicates)
        rfq_lines = self.env['purchase.order.line'].search(rfq_domain)
        counted_rfq_lines = set()
        in_rfq_qty = 0
        for line in rfq_lines:
            if line.id not in counted_rfq_lines:
                in_rfq_qty += line.product_qty
                counted_rfq_lines.add(line.id)

        # Search for confirmed POs - Match THIS production specifically
        po_domain = [
            ('product_id', '=', material.id),
            ('order_id.state', 'in', ['purchase', 'done']),
            '|',
            ('order_id.origin', '=', production.name),  # EXACT match
            '&',
            ('order_id.id', 'in', linked_po_ids),
            ('order_id.origin', 'ilike', production.name)
        ]

        # Get unique PO lines (avoid duplicates)
        po_lines = self.env['purchase.order.line'].search(po_domain)
        counted_po_lines = set()
        in_po_qty = 0
        received_qty = 0
        for line in po_lines:
            if line.id not in counted_po_lines:
                in_po_qty += line.product_qty
                received_qty += line.qty_received
                counted_po_lines.add(line.id)

        # Determine status
        if free_stock >= remaining_required:
            status = 'sufficient'
        elif in_po_qty > 0 or received_qty > 0:
            status = 'ordered'
        elif free_stock > 0:
            status = 'partial'
        else:
            status = 'shortage'

        # Calculate costs
        standard_cost = material.standard_price
        total_cost = required_qty * standard_cost
        unit_weight = material.weight or 0

        return {
            'production_order': production.name,
            'component': component.display_name,
            'material': material.display_name,
            'uom': material.uom_id.name,
            'unit_weight': unit_weight,
            'required_qty': required_qty,
            'available_stock': available_stock,
            'reserved_qty': reserved_qty,
            'free_stock': free_stock,
            'shortage_qty': shortage_qty,
            'in_rfq_qty': in_rfq_qty,  # Fixed: only for THIS production
            'in_po_qty': in_po_qty,  # Fixed: only for THIS production
            'received_qty': received_qty,
            'issued_qty': issued_qty,
            'status': status,
            'standard_cost': standard_cost,
            'total_cost': total_cost,
        }

    def action_open_operations_view(self):
        """Open operations view showing only incomplete operations"""
        self.ensure_one()

        # Count total operations
        total_ops = self.env['work.order.operation.line'].search_count([
            ('execution_id', '=', self.id),
        ])

        if total_ops == 0:
            raise UserError(_(
                'No operations found!\n\n'
                'This can happen if:\n'
                '1. Production orders have no BOMs with operations\n'
                '2. Workorders were not created automatically\n\n'
                'Please check:\n'
                '- BOMs have routing operations defined\n'
                '- Production orders are confirmed\n'
                '- Workorders exist for each production'
            ))

        return {
            'type': 'ir.actions.act_window',
            'name': _('Work Order Operations'),
            'res_model': 'work.order.operation.line',
            'view_mode': 'tree,form',
            'domain': [
                ('execution_id', '=', self.id),
            ],
            'context': {
                'default_execution_id': self.id,
                'search_default_filter_not_completed': 1,
            },
            'target': 'current',
        }

    def action_open_production_report(self):
        """Open production progress report"""
        return {
            'type': 'ir.actions.act_window',
            'name': _('Production Progress Report'),
            'res_model': 'production.progress.report',
            'view_mode': 'pivot,graph,tree',
            'context': {
                'search_default_project_id': self.project_id.id,
                'search_default_product_id': self.product_id.id,
            },
            'target': 'current',
        }

    def action_view_material_issues(self):
        """View material issues for selected work orders"""
        self.ensure_one()

        selected_lines = self.work_order_line_ids.filtered(lambda l: l.selected)
        if not selected_lines:
            raise UserError(_('Please select at least one work order first!'))

        production_ids = selected_lines.mapped('production_id').ids

        # Get material moves (raw material consumption)
        # Check both raw_material_production_id and production_id fields
        moves = self.env['stock.move'].search([
            '|',
            ('raw_material_production_id', 'in', production_ids),
            '&',
            ('production_id', 'in', production_ids),
            ('location_dest_id.usage', '=', 'production')
        ])

        # If still no moves found, try to get moves from move lines
        if not moves:
            move_lines = self.env['stock.move.line'].search([
                ('production_id', 'in', production_ids),
                ('location_dest_id.usage', '=', 'production')
            ])
            moves = move_lines.mapped('move_id')

        return {
            'type': 'ir.actions.act_window',
            'name': _('Material Issues - Selected Work Orders'),
            'res_model': 'stock.move',
            'view_mode': 'tree,form',
            'domain': [('id', 'in', moves.ids)],
            'context': {
                'default_location_id': self.env.ref('stock.stock_location_stock').id,
                'search_default_by_product': 1,
            },
            'target': 'current',
            'help': """<p class="o_view_nocontent_smiling_face">
                    No material moves found for selected work orders!
                </p>
                <p>
                    Material moves will appear here once:
                    <ul>
                        <li>Production orders are confirmed</li>
                        <li>Materials are reserved or issued</li>
                    </ul>
                </p>"""
        }

    def action_view_operations_actual(self):
        """View actual operations (workorders) for selected work orders"""
        self.ensure_one()

        selected_lines = self.work_order_line_ids.filtered(lambda l: l.selected)
        if not selected_lines:
            raise UserError(_('Please select at least one work order first!'))

        production_ids = selected_lines.mapped('production_id').ids

        # Get all workorders for selected productions
        workorders = self.env['mrp.workorder'].search([
            ('production_id', 'in', production_ids),
        ])

        return {
            'type': 'ir.actions.act_window',
            'name': _('Operations Actual - Selected Work Orders'),
            'res_model': 'mrp.workorder',
            'view_mode': 'tree,form,gantt,pivot',
            'domain': [('id', 'in', workorders.ids)],
            'context': {
                'search_default_group_workcenter': 1,
            },
            'target': 'current',
        }


class WorkOrderExecutionLine(models.Model):
    _name = 'work.order.execution.line'
    _description = 'Work Order Execution Line'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    execution_id = fields.Many2one(
        'work.order.execution',
        string='Execution',
        required=True,
        ondelete='cascade'
    )
    selected = fields.Boolean(
        string='Select',
        help='Select this line to execute'
    )
    component_id = fields.Many2one(
        'product.product',
        string='Component',
        required=True
    )
    quantity = fields.Float(
        string='Quantity',
        digits='Product Unit of Measure'
    )
    weight = fields.Float(
        string='Weight',
        digits='Stock Weight'
    )
    production_id = fields.Many2one(
        'mrp.production',
        string='Production Order',
        required=True
    )
    production_state = fields.Selection(
        related='production_id.state',
        string='Production State',
        store=True
    )

    operation_line_ids = fields.One2many(
        'work.order.operation.line',
        'execution_line_id',
        string='Operations'
    )

    current_operation = fields.Char(
        string='Current Operation',
        compute='_compute_current_operation'
    )
    progress_percentage = fields.Float(
        string='Progress %',
        compute='_compute_progress'
    )

    @api.depends('production_id', 'production_id.workorder_ids', 'production_id.workorder_ids.state')
    def _compute_current_operation(self):
        for line in self:
            if line.production_id and line.production_id.workorder_ids:
                current_wo = line.production_id.workorder_ids.filtered(
                    lambda w: w.state in ('ready', 'progress')
                )
                if current_wo:
                    line.current_operation = current_wo[0].name
                else:
                    done_count = len(line.production_id.workorder_ids.filtered(lambda w: w.state == 'done'))
                    total_count = len(line.production_id.workorder_ids)
                    if done_count == total_count:
                        line.current_operation = _('All Operations Complete')
                    else:
                        line.current_operation = _('Not Started')
            else:
                line.current_operation = _('No Operations')

    @api.depends('production_id', 'production_id.workorder_ids.state')
    def _compute_progress(self):
        for line in self:
            if line.production_id and line.production_id.workorder_ids:
                total = len(line.production_id.workorder_ids)
                done = len(line.production_id.workorder_ids.filtered(
                    lambda w: w.state == 'done'
                ))
                line.progress_percentage = (done / total * 100) if total > 0 else 0
            else:
                line.progress_percentage = 0

    def action_start_production(self):
        """Start production order"""
        self.ensure_one()

        if self.production_id.state == 'draft':
            self.production_id.action_confirm()

        if self.production_id.state == 'confirmed':
            # Check availability and start
            self.production_id.action_assign()

            # Start first work order if exists
            if self.production_id.workorder_ids:
                first_wo = self.production_id.workorder_ids.filtered(
                    lambda w: w.state in ('pending', 'ready', 'waiting')
                )
                if first_wo:
                    first_wo[0].button_start()

    def action_next_operation(self):
        """Move to next operation"""
        self.ensure_one()

        if not self.production_id.workorder_ids:
            raise UserError(_('No work orders found for this production!'))

        # Find current work order
        current_wo = self.production_id.workorder_ids.filtered(
            lambda w: w.state == 'progress'
        )

        if current_wo:
            # Finish current and start next
            current_wo[0].button_finish()

            next_wo = self.production_id.workorder_ids.filtered(
                lambda w: w.state in ('ready', 'waiting')
            )
            if next_wo:
                next_wo[0].button_start()
        else:
            raise UserError(_('No work order in progress!'))

    def action_view_production(self):
        """View production order"""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Production Order'),
            'res_model': 'mrp.production',
            'view_mode': 'form',
            'res_id': self.production_id.id,
            'target': 'current',
        }


class WorkOrderOperationLine(models.Model):
    _name = 'work.order.operation.line'
    _description = 'Work Order Operation Line'
    _order = 'sequence, id'

    sequence = fields.Integer(string='Sequence', default=10)
    execution_line_id = fields.Many2one(
        'work.order.execution.line',
        string='Execution Line',
        required=True,
        ondelete='cascade'
    )
    execution_id = fields.Many2one(
        related='execution_line_id.execution_id',
        string='Execution',
        store=True,
        index=True
    )
    component_id = fields.Many2one(
        related='execution_line_id.component_id',
        string='Component',
        store=True
    )
    production_id = fields.Many2one(
        related='execution_line_id.production_id',
        string='Production Order',
        store=True,
        index=True
    )
    workorder_id = fields.Many2one(
        'mrp.workorder',
        string='Work Order',
        index=True
    )
    name = fields.Char(string='Operation', required=True)
    operation_id = fields.Many2one(
        'mrp.routing.workcenter',
        string='Operation',
        related='workorder_id.operation_id',
        store=True
    )
    workcenter_id = fields.Many2one(
        'mrp.workcenter',
        string='Work Center'
    )
    state = fields.Selection(
        related='workorder_id.state',
        string='State',
        store=True
    )
    duration_expected = fields.Float(
        string='Expected Duration (minutes)'
    )
    duration_real = fields.Float(
        related='workorder_id.duration',
        string='Real Duration (minutes)'
    )
    qty_production = fields.Float(
        related='workorder_id.qty_production',
        string='Quantity to Produce',
        store=True
    )
    qty_produced = fields.Float(
        related='workorder_id.qty_produced',
        string='Quantity Produced',
        store=True
    )

    # New fields for tracking
    selected = fields.Boolean(
        string='Select',
        help='Select this operation to execute'
    )
    is_completed = fields.Boolean(
        string='Completed',
        compute='_compute_is_completed',
        store=True,
        index=True
    )
    progress_percentage = fields.Float(
        string='Progress %',
        compute='_compute_progress',
        store=True
    )
    date_start = fields.Datetime(
        related='workorder_id.date_start',
        string='Start Date',
        store=True
    )
    date_finished = fields.Datetime(
        related='workorder_id.date_finished',
        string='Finish Date',
        store=True
    )

    @api.depends('state')
    def _compute_is_completed(self):
        for record in self:
            record.is_completed = record.state in ('done', 'cancel')

    @api.depends('qty_production', 'qty_produced')
    def _compute_progress(self):
        for record in self:
            if record.qty_production:
                record.progress_percentage = (record.qty_produced / record.qty_production) * 100
            else:
                record.progress_percentage = 0.0

    def action_open_workorder(self):
        """Open the work order"""
        self.ensure_one()
        if not self.workorder_id:
            raise UserError(_('No work order linked to this operation!'))
        return {
            'type': 'ir.actions.act_window',
            'name': _('Work Order'),
            'res_model': 'mrp.workorder',
            'res_id': self.workorder_id.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_start(self):
        """Start the work order"""
        for record in self:
            if record.workorder_id and record.state in ('pending', 'ready', 'waiting'):
                record.workorder_id.button_start()

    def action_finish(self):
        """Finish the work order"""
        for record in self:
            if record.workorder_id and record.state in ('progress', 'to_close'):
                record.workorder_id.button_finish()


class WorkOrderOperationReport(models.Model):
    """Report model for operation-based tracking"""
    _name = 'work.order.operation.report'
    _description = 'Work Order Operation Report'
    _auto = False
    _order = 'production_name, component_name, sequence'

    id = fields.Integer(string='ID', readonly=True)
    execution_id = fields.Many2one('work.order.execution', string='Execution', readonly=True)
    production_id = fields.Many2one('mrp.production', string='Production Order', readonly=True)
    production_name = fields.Char(string='Production Order', readonly=True)
    component_id = fields.Many2one('product.product', string='Component', readonly=True)
    component_name = fields.Char(string='Component', readonly=True)
    workorder_id = fields.Many2one('mrp.workorder', string='Work Order', readonly=True)
    operation_name = fields.Char(string='Operation', readonly=True)
    workcenter_name = fields.Char(string='Work Center', readonly=True)
    sequence = fields.Integer(string='Sequence', readonly=True)
    state = fields.Selection([
        ('pending', 'Pending'),
        ('waiting', 'Waiting'),
        ('ready', 'Ready'),
        ('progress', 'In Progress'),
        ('done', 'Done'),
        ('cancel', 'Cancelled')
    ], string='State', readonly=True)
    qty_production = fields.Float(string='Quantity', readonly=True)
    qty_produced = fields.Float(string='Produced', readonly=True)
    progress_percentage = fields.Float(string='Progress %', readonly=True)
    duration_expected = fields.Float(string='Expected Duration', readonly=True)
    duration_real = fields.Float(string='Real Duration', readonly=True)
    date_start = fields.Datetime(string='Start Date', readonly=True)
    date_finished = fields.Datetime(string='Finish Date', readonly=True)

    def init(self):
        tools.drop_view_if_exists(self._cr, 'work_order_operation_report')
        self._cr.execute("""
            CREATE OR REPLACE VIEW work_order_operation_report AS (
                SELECT 
                    wol.id as id,
                    wol.execution_id as execution_id,
                    wel.production_id as production_id,
                    mp.name as production_name,
                    wel.component_id as component_id,
                    COALESCE(pp.default_code, pt.name::text, 'Component') as component_name,
                    wol.workorder_id as workorder_id,
                    wol.name as operation_name,
                    mw.name as workcenter_name,
                    wol.sequence as sequence,
                    COALESCE(mwo.state, 'pending') as state,
                    0.0 as qty_production,
                    0.0 as qty_produced,
                    0.0 as progress_percentage,
                    COALESCE(wol.duration_expected, 0) as duration_expected,
                    0.0 as duration_real,
                    mwo.date_start as date_start,
                    mwo.date_finished as date_finished
                FROM work_order_operation_line wol
                LEFT JOIN work_order_execution_line wel ON wol.execution_line_id = wel.id
                LEFT JOIN mrp_production mp ON wel.production_id = mp.id
                LEFT JOIN product_product pp ON wel.component_id = pp.id
                LEFT JOIN product_template pt ON pp.product_tmpl_id = pt.id
                LEFT JOIN mrp_workcenter mw ON wol.workcenter_id = mw.id
                LEFT JOIN mrp_workorder mwo ON wol.workorder_id = mwo.id
            )
        """)