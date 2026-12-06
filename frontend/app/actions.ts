'use server';

import { revalidatePath } from 'next/cache';
import { isAuthenticated } from '../lib/auth';
import pool from '../lib/db';

const VALID_STATUSES = new Set([
  'Applied',
  'Interviewing',
  'Offer',
  'Rejected',
  'Ignore',
]);

const UUID_REGEX =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function parseApplicationId(id: number | string): number | string | null {
  if (typeof id === 'number') {
    return Number.isInteger(id) && id > 0 ? id : null;
  }

  const trimmed = String(id).trim();
  if (UUID_REGEX.test(trimmed)) {
    return trimmed;
  }

  const numericId = Number(trimmed);
  if (/^\d+$/.test(trimmed) && Number.isInteger(numericId) && numericId > 0) {
    return numericId;
  }

  return null;
}

export async function updateApplicationStatus(id: number | string, newStatus: string) {
  try {
    if (!(await isAuthenticated())) {
      return { success: false, error: 'Unauthorized' };
    }

    const applicationId = parseApplicationId(id);
    const normalizedStatus = String(newStatus).trim();

    if (applicationId === null) {
      return { success: false, error: 'Invalid application id' };
    }

    if (!VALID_STATUSES.has(normalizedStatus)) {
      return { success: false, error: 'Invalid status' };
    }

    const result = await pool.query(
      'UPDATE applications SET status = $1, last_updated = CURRENT_TIMESTAMP WHERE id = $2',
      [normalizedStatus, applicationId]
    );

    if (result.rowCount === 0) {
      return { success: false, error: 'Application not found' };
    }

    revalidatePath('/');

    return { success: true };
  } catch (error) {
    console.error('Failed to update application status:', error);
    return { success: false, error: 'Database update failed' };
  }
}