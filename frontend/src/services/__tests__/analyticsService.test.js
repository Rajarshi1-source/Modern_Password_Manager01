import { afterEach, expect, it, vi } from 'vitest';
import axios from 'axios';
import { analyticsService } from '../analyticsService';

afterEach(() => {
  analyticsService.stopAutoFlush();
  vi.restoreAllMocks();
});

it('forgets the user when a session ends, and records and sends nothing', async () => {
  const post = vi.spyOn(axios, 'post').mockResolvedValue({});
  await analyticsService.initialize({ userId: 7, email: 'owner@example.com' });
  analyticsService.eventQueue = [];
  // App.jsx calls it when signing out and again when its effect is cleaned up.
  await analyticsService.endSession();
  await analyticsService.endSession();
  expect(analyticsService.eventQueue.map((e) => e.name)).toEqual([]);
  expect(analyticsService.userContext).toMatchObject({ userId: null, email: null });
  expect(post).not.toHaveBeenCalled();
});
