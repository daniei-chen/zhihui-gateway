'use client';

import * as React from 'react';
import {motion, isMotionComponent, type HTMLMotionProps} from 'motion/react';
import {cn} from '@/lib/utils';

type AnyProps = Record<string, unknown>;

type DOMMotionProps<T extends HTMLElement = HTMLElement> = Omit<
  HTMLMotionProps<keyof HTMLElementTagNameMap>,
  'ref'
> & { ref?: React.Ref<T> };

type WithAsChild<Base extends object> =
  | (Base & { asChild: true; children: React.ReactElement })
  | (Base & { asChild?: false | undefined });

type SlotProps<T extends HTMLElement = HTMLElement> = {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  children?: any;
} & DOMMotionProps<T>;

function CustomSlotContent({slotElementType, ...props}: AnyProps & {slotElementType: React.ElementType}) {
  return React.createElement(slotElementType, props);
}

const MotionCustomSlot = motion.create(CustomSlotContent);

function mergeRefs<T>(
    ...refs: (React.Ref<T> | undefined)[]
): React.RefCallback<T> {
  return (node) => {
    const cleanups = refs.map((ref) => {
      if (!ref) return;
      if (typeof ref === 'function') {
        return ref(node);
      } else {
        (ref as React.RefObject<T | null>).current = node;
      }
    });
    return () => {
      refs.forEach((ref, index) => {
        const cleanup = cleanups[index];
        if (typeof cleanup === 'function') cleanup();
        else if (typeof ref === 'function') ref(null);
        else if (ref) (ref as React.RefObject<T | null>).current = null;
      });
    };
  };
}

function mergeProps<T extends HTMLElement>(
    childProps: AnyProps,
    slotProps: DOMMotionProps<T>,
): AnyProps {
  const merged: AnyProps = {...childProps, ...slotProps};

  if (childProps.className || slotProps.className) {
    merged.className = cn(
      childProps.className as string,
      slotProps.className as string,
    );
  }

  if (childProps.style || slotProps.style) {
    merged.style = {
      ...(childProps.style as React.CSSProperties),
      ...(slotProps.style as React.CSSProperties),
    };
  }

  return merged;
}

function Slot<T extends HTMLElement = HTMLElement>({
  children,
  ref,
  ...props
}: SlotProps<T>) {
  const element = React.isValidElement<AnyProps>(children) ? children : null;
  const {ref: childRef, ...childProps} = element?.props ?? {};
  const attach = React.useCallback((node: T | null) => mergeRefs(childRef as React.Ref<T>, ref)(node),
    [childRef, ref]);
  if (!element || element.type === React.Fragment) return element;
  const merged = {...mergeProps(childProps, props), ref: attach};
  if (isMotionComponent(element.type)) return React.cloneElement(element, merged);
  const type = element.type;
  if (typeof type === 'string' && type !== 'create') {
    // Motion caches intrinsic wrappers and selects the correct HTML/SVG renderer.
    const NativeSlot = motion[type as keyof HTMLElementTagNameMap];
    return React.createElement(NativeSlot as React.ElementType, merged);
  }
  return <MotionCustomSlot {...merged} slotElementType={type as React.ElementType} />;
}

export {
  Slot,
  type SlotProps,
  type WithAsChild,
  type DOMMotionProps,
  type AnyProps,
};
